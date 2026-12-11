import os
import unittest
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET_KEY"] = "test-only-not-a-deployment-secret"

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app import main
from backend.app.database import Base
from backend.app.models import Stock
from backend.app.ngx_client import normalize_stock
from backend.app.services import upsert_stock


class DailyLeadersTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)

    def test_daily_move_uses_previous_close_not_open(self):
        values = dict(symbol="NGXGROUP", last_price=152, previous_close=168.8,
                      open_price=182.6923, percent_change=-16.8)
        for row in [main.intraday_leader_payload(Stock(**values)),
                    main.intraday_leader_payload_from_dict(values)]:
            self.assertAlmostEqual(row["change"], -16.8)
            self.assertAlmostEqual(row["percent_change"], -9.952606635)

    def test_invalid_baselines_and_unverified_outliers_are_excluded(self):
        for previous in [None, 0, -1, float("nan"), float("inf"), 182.6923, 100]:
            values = dict(symbol="TEST", last_price=152, previous_close=previous, open_price=152)
            self.assertIsNone(main.intraday_leader_payload(Stock(**values)))
            self.assertIsNone(main.intraday_leader_payload_from_dict(values))

    @patch("backend.app.main.fetch_all_stocks_from_ngx_cached")
    def test_synced_doclib_quotes_rank_actual_percentages_and_exclude_zero(self, fetch):
        for symbol, price, delta in [("NGXGROUP", 152, -16.8), ("JAIZBANK", 7.15, .65),
                                     ("CONHALLPLC", 6.98, .21), ("ZENITHBANK", 106.5, 0)]:
            upsert_stock(self.db, normalize_stock({"SYMBOL": symbol, "Value": price,
                                                  "PercChange": delta}, "ngx_doclib"))
        self.db.commit()
        result = main.market_leaders_payload(self.db, 6)
        self.assertEqual([r["symbol"] for r in result["top_movers"]], ["JAIZBANK", "CONHALLPLC"])
        self.assertEqual([r["symbol"] for r in result["top_losers"]], ["NGXGROUP"])
        self.assertAlmostEqual(result["top_losers"][0]["percent_change"], -9.952606635)
        fetch.assert_not_called()

    @patch("backend.app.main.fetch_all_stocks_from_ngx_cached")
    def test_empty_database_live_fallback_uses_same_daily_logic(self, fetch):
        fetch.return_value = [dict(symbol="GAIN", last_price=110, previous_close=100, open_price=90),
                              dict(symbol="LOSS", last_price=90, previous_close=100, open_price=110),
                              dict(symbol="BAD", last_price=70, previous_close=100)]
        result = main.market_leaders_payload(self.db, 6)
        self.assertEqual(result["top_movers"][0]["percent_change"], 10)
        self.assertEqual(result["top_losers"][0]["percent_change"], -10)
        self.assertEqual(len(result["top_losers"]), 1)

    @patch("backend.app.main.fetch_all_stocks_from_ngx_cached")
    def test_all_flat_market_has_no_gainers_or_losers(self, fetch):
        self.db.add_all([Stock(symbol=f"FLAT{i}", last_price=100, previous_close=100,
                               percent_change=9 if i % 2 else -9) for i in range(10)])
        self.db.commit()
        self.assertEqual(main.market_leaders_payload(self.db, 5), {"top_movers": [], "top_losers": []})
        fetch.assert_not_called()

    def test_one_sided_markets_never_fill_opposite_list(self):
        for direction in (1, -1):
            with self.subTest(direction=direction):
                self.db.query(Stock).delete()
                self.db.add_all([Stock(symbol=f"MOVE{i}", last_price=100 + direction * i,
                                       previous_close=100) for i in range(4)])
                self.db.commit()
                result = main.market_leaders_payload(self.db, 5)
                active, empty = ("top_movers", "top_losers") if direction > 0 else ("top_losers", "top_movers")
                self.assertEqual([r["symbol"] for r in result[active]], ["MOVE3", "MOVE2", "MOVE1"])
                self.assertEqual(result[empty], [])

    def test_ranking_uses_percent_not_naira_and_applies_limit_after_filtering(self):
        rows = [
            ("SMALLGAIN", 11, 10), ("BIGGAIN", 1050, 1000),
            ("LOWGAIN", 101, 100), ("SMALLLOSS", 9, 10),
            ("BIGLOSS", 950, 1000), ("LOWLOSS", 99, 100),
            ("FLAT", 100, 100),
        ]
        self.db.add_all([Stock(symbol=s, last_price=p, previous_close=b) for s, p, b in rows])
        self.db.commit()
        result = main.market_leaders_payload(self.db, 2)
        self.assertEqual([r["symbol"] for r in result["top_movers"]], ["SMALLGAIN", "BIGGAIN"])
        self.assertEqual([r["symbol"] for r in result["top_losers"]], ["SMALLLOSS", "BIGLOSS"])
        self.assertEqual([r["percent_change"] for r in result["top_movers"]], [10, 5])
        self.assertEqual([r["percent_change"] for r in result["top_losers"]], [-10, -5])

    def test_changes_displaying_as_zero_are_excluded_but_small_moves_remain(self):
        self.db.add_all([Stock(symbol=s, last_price=p, previous_close=100)
                         for s, p in [("TINYGAIN", 100.004), ("TINYLOSS", 99.996),
                                      ("GAIN", 100.01), ("LOSS", 99.99)]])
        self.db.commit()
        result = main.market_leaders_payload(self.db, 5)
        self.assertEqual([r["symbol"] for r in result["top_movers"]], ["GAIN"])
        self.assertEqual([r["symbol"] for r in result["top_losers"]], ["LOSS"])

    def test_both_adapters_apply_formula_to_every_stock_in_204_stock_batches(self):
        for source in ("ngxpulse", "ngx_doclib"):
            with self.subTest(source=source):
                self.db.query(Stock).delete()
                expected = {}
                for i in range(204):
                    symbol = f"STOCK{i:03}"
                    baseline = 10 + i * 10
                    percent = i % 21 - 10
                    current = baseline * (1 + percent / 100)
                    delta = current - baseline
                    raw = ({"symbol": symbol, "current_price": current, "previous_close": baseline,
                            "change_percent": delta, "open_price": current}
                           if source == "ngxpulse" else
                           {"SYMBOL": symbol, "Value": current, "PercChange": delta})
                    quote = normalize_stock(raw, source)
                    self.assertAlmostEqual(quote["percent_change"], percent)
                    self.assertAlmostEqual(quote["previous_close"], baseline)
                    upsert_stock(self.db, quote)
                    expected[symbol] = percent
                self.db.commit()
                result = main.market_leaders_payload(self.db, 204)
                actual = {r["symbol"]: r["percent_change"] for key in result for r in result[key]}
                self.assertEqual(set(actual), {s for s, p in expected.items() if p != 0})
                for symbol, percent in actual.items():
                    self.assertAlmostEqual(percent, expected[symbol], places=3)
                gainers = [r["percent_change"] for r in result["top_movers"]]
                losers = [r["percent_change"] for r in result["top_losers"]]
                self.assertEqual(gainers, sorted(gainers, reverse=True))
                self.assertEqual(losers, sorted(losers))
