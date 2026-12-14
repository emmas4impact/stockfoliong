import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET_KEY"] = "test-only-not-a-deployment-secret"

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from backend.app import main
from backend.app.auth import get_current_user
from backend.app.database import Base, get_db
from backend.app.fixed_income import fetch_fixed_income, fixed_income_snapshot, refresh_fixed_income
from backend.app.models import User
from backend.app.ngx_client import NgxFetchError
from backend.app.services import cache_api_payload


class FixedIncomeTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        self.now = datetime.now(timezone.utc)
        self.bond = dict(ticker="FG152028S1", name="FGN 15% 2028", currency="NGN",
                         bond_type="govt_local", issuer_type="sovereign", coupon_rate=15,
                         clean_price=80.5, yield_to_maturity=None, maturity_date="2028-12-31")
        self.auction = dict(country="Nigeria", instrument_type="tbill", tenor_days=91,
                            tenor_label="91-day", auction_date="2026-12-09", currency="NGN",
                            stop_rate=16.34, settlement_date=None)

    def snapshot(self, data, **changes):
        return {"data": data, "updated_at": self.now.isoformat(),
                "fetched_at": self.now.isoformat(), "source": "NGX", **changes}

    def test_provider_validation_and_no_invented_yields_or_amount_units(self):
        response = Mock(status_code=200)
        response.json.return_value = dict(success=True, updated_at=self.now.isoformat(), data=[self.bond])
        session = Mock()
        session.get.return_value = response
        with patch("backend.app.fixed_income._get_session", return_value=session), \
             patch("backend.app.fixed_income._ngxpulse_headers", return_value={"X-API-Key": "test"}):
            data = fetch_fixed_income("bonds")
            self.assertIsNone(data["data"][0]["yield_to_maturity"])
            self.assertEqual(data["data"][0]["coupon_rate"], 15)
            self.assertEqual(session.get.call_args.kwargs["timeout"], 20)
            self.assertFalse(session.get.call_args.kwargs["allow_redirects"])
            response.json.return_value["data"] = [{**self.auction, "offered_amount": 100000},
                                                   {**self.auction, "instrument_type": "cp"}]
            data = fetch_fixed_income("auctions")
            self.assertNotIn("offered_amount", data["data"][0])
            self.assertEqual(data["data"][1]["instrument_type"], "cp")
            response.json.return_value["data"] = [{**self.bond, "coupon_rate": float("inf")}]
            with self.assertRaises(NgxFetchError):
                fetch_fixed_income("bonds")
            response.json.return_value = {"success": False, "data": []}
            with self.assertRaises(NgxFetchError):
                fetch_fixed_income("bonds")
            response.status_code = 429
            with self.assertRaisesRegex(NgxFetchError, "HTTP 429"):
                fetch_fixed_income("auctions")

    def test_independent_refresh_preserves_saved_feed_and_backs_off(self):
        old = self.now - timedelta(days=1)
        cache_api_payload(self.db, cache_key="fixed_income:bonds",
                          payload=self.snapshot([self.bond], updated_at=old.isoformat()))
        self.db.commit()
        with patch("backend.app.fixed_income.get_settings", return_value=SimpleNamespace(ngxpulse_enabled=True)), \
             patch("backend.app.fixed_income.fetch_fixed_income", side_effect=[NgxFetchError("limit"),
                   self.snapshot([self.auction])]) as fetch:
            refresh_fixed_income(self.db)
            refresh_fixed_income(self.db)
            self.assertEqual(fetch.call_count, 2)
        data = fixed_income_snapshot(self.db)
        self.assertEqual(data["bonds"]["data"], [self.bond])
        self.assertEqual(data["bonds"]["status"], "stale")
        self.assertEqual(data["auctions"]["status"], "current")

    def test_older_upstream_snapshot_does_not_replace_newer_data(self):
        cache_api_payload(self.db, cache_key="fixed_income:bonds", payload=self.snapshot([self.bond]))
        self.db.commit()
        with patch("backend.app.fixed_income.get_settings", return_value=SimpleNamespace(ngxpulse_enabled=True)), \
             patch("backend.app.fixed_income.fetch_fixed_income", return_value=self.snapshot([], updated_at=(self.now - timedelta(days=1)).isoformat())):
            refresh_fixed_income(self.db)
        self.assertEqual(fixed_income_snapshot(self.db)["bonds"]["data"], [self.bond])

    def test_endpoint_requires_login_and_reads_only_database(self):
        main.app.dependency_overrides[get_db] = lambda: self.db
        self.addCleanup(main.app.dependency_overrides.clear)
        async def get():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url="http://test") as client:
                return await client.get("/market/fixed-income")
        self.assertEqual(asyncio.run(get()).status_code, 401)
        main.app.dependency_overrides[get_current_user] = lambda: User(email="test@example.com", password_hash="unused")
        with patch("backend.app.fixed_income.fetch_fixed_income", side_effect=AssertionError("No provider call")):
            response = asyncio.run(get())
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["bonds"]["status"], "unavailable")
            cache_api_payload(self.db, cache_key="fixed_income:bonds", payload=self.snapshot([self.bond]))
            self.db.commit()
            self.assertEqual(asyncio.run(get()).json()["bonds"]["data"], [self.bond])

    def test_received_time_does_not_make_old_provider_data_current(self):
        cache_api_payload(self.db, cache_key="fixed_income:bonds",
                          payload=self.snapshot([self.bond], updated_at=(self.now - timedelta(hours=2)).isoformat()))
        self.db.commit()
        self.assertEqual(fixed_income_snapshot(self.db, self.now)["bonds"]["status"], "stale")
