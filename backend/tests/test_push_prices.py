import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET_KEY"] = "test-only-not-a-deployment-secret"

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.app.database import Base
from backend.app.models import MarketStatus, PushDeviceToken, Stock, User
from backend.app.push import dispatch_market_price_alerts


class PushPriceTests(unittest.TestCase):
    def setUp(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = Session(engine)
        self.addCleanup(self.db.close)
        user = User(email="quotes@example.test", password_hash="not-a-password")
        self.db.add(user)
        self.db.flush()
        self.db.add_all([
            PushDeviceToken(user_id=user.id, token="fake-token", platform="android"),
            MarketStatus(status="OPEN"),
        ])
        self.db.commit()
        self.settings = SimpleNamespace(push_alert_threshold_percent=5)
        for target, result in [("_is_live_market_session", True),
                               ("_dispatch_dividend_alerts", (0, 0)),
                               ("_deliver_push_bundle", 1)]:
            patcher = patch(f"backend.app.push.{target}", return_value=result)
            mock = patcher.start()
            self.addCleanup(patcher.stop)
            if target == "_deliver_push_bundle":
                self.deliver = mock

    def dispatch(self):
        self.db.commit()
        result = dispatch_market_price_alerts(self.db, self.settings)
        alerts = [call.kwargs for call in self.deliver.call_args_list
                  if call.kwargs["data"]["type"] == "market_price_alert"]
        return result, alerts

    def test_old_corrupt_percentages_are_recomputed_before_sending(self):
        self.db.add_all([
            Stock(symbol="DANGCEM", last_price=1190.7, previous_close=1323, percent_change=-132.3),
            Stock(symbol="BUACEMENT", last_price=270, previous_close=298, percent_change=-28),
            Stock(symbol="DANGREF", last_price=532, previous_close=555, percent_change=-23),
            Stock(symbol="HBMNG", last_price=329, previous_close=335, percent_change=-6),
            Stock(symbol="GAIN", last_price=110, previous_close=100, percent_change=-10),
        ])
        result, alerts = self.dispatch()
        self.assertEqual(result["stock_alerts_sent"], 3)
        by_symbol = {a["data"]["symbol"]: a for a in alerts}
        self.assertIn("(-10.00% today)", by_symbol["DANGCEM"]["body"])
        self.assertIn("(-9.40% today)", by_symbol["BUACEMENT"]["body"])
        self.assertIn("(+10.00% today)", by_symbol["GAIN"]["body"])
        self.assertEqual(by_symbol["GAIN"]["data"]["change_percent"], "10.0000")
        self.assertNotIn("HBMNG", by_symbol)
        self.assertNotIn("DANGREF", by_symbol)
        self.deliver.reset_mock()
        result, alerts = self.dispatch()
        self.assertEqual(result["stock_alerts_sent"], 0)
        self.assertEqual(alerts, [])

    def test_unverified_or_out_of_band_moves_are_not_sent_or_clamped(self):
        self.db.add_all([
            Stock(symbol="MISSING", last_price=100, percent_change=9),
            Stock(symbol="ZERO", last_price=100, previous_close=0, percent_change=9),
            Stock(symbol="NEGATIVE", last_price=100, previous_close=-100, percent_change=-132.3),
            Stock(symbol="GAIN", last_price=128, previous_close=100, percent_change=9),
            Stock(symbol="LOSS", last_price=72, previous_close=100, percent_change=-9),
            Stock(symbol="INFINITE", last_price=float("inf"), previous_close=100, percent_change=9),
        ])
        with self.assertLogs("stockfoliong", level="WARNING") as logs:
            result, alerts = self.dispatch()
        self.assertEqual(result["stock_alerts_sent"], 0)
        self.assertEqual(alerts, [])
        self.assertTrue(any("out-of-band" in message for message in logs.output))

    def test_valid_price_pair_does_not_need_a_saved_percentage(self):
        self.db.add(Stock(symbol="VALID", last_price=105, previous_close=100))
        result, alerts = self.dispatch()
        self.assertEqual(result["stock_alerts_sent"], 1)
        self.assertIn("(+5.00% today)", alerts[0]["body"])
