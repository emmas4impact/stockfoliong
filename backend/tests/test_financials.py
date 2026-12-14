import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["JWT_SECRET_KEY"] = "test-only-not-a-deployment-secret"

import httpx
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from backend.app import main
from backend.app.auth import get_current_user
from backend.app.database import Base, get_db
from backend.app.financials import StatementInput, get_financials, statement_history, valuation_snapshot
from backend.app.models import FinancialStatement, FundamentalObservation, PortfolioHolding, Stock, User


def statement(year=2025, **changes):
    values = dict(fiscal_year=year, basis="annual", period_start=f"{year}-01-01",
                  period_end=f"{year}-12-31", currency="NGN", audited=True,
                  source_url="https://doclib.ngxgroup.com/report.pdf", source_title="Annual report",
                  metrics={"revenue": 1200, "total_equity": 500, "eps": 2.4}, reviewed=True)
    values.update(changes)
    return StatementInput.model_validate(values)


class FinancialsTests(unittest.TestCase):
    def test_market_ideas_endpoint_returns_cached_signals_without_provider_calls(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            for symbol, pe, pb in [("ACCESSCORP", 8, .8), ("GTCO", 10, 1),
                                   ("FCMB", 10, 1), ("UBA", 12, 1.2)]:
                db.add(Stock(symbol=symbol, sector="Banks", last_price=10))
                db.add(FundamentalObservation(
                    observation_key=f"{symbol}:fundamentals", stock_symbol=symbol,
                    source="ngxpulse", observed_at=now - timedelta(hours=1),
                    inputs={"fundamentals": {"pe_ratio": pe, "pb_ratio": pb,
                                              "updated_at": now.isoformat()}}))
                # A subsequent quote-only sync must not erase cached valuations.
                db.add(FundamentalObservation(
                    observation_key=f"{symbol}:quote", stock_symbol=symbol,
                    source="ngx_doclib", observed_at=now, inputs={}))
            db.commit()
            main.app.dependency_overrides[get_db] = lambda: db
            main.app.dependency_overrides[get_current_user] = lambda: User(
                email="investor@example.test", password_hash="unused")
            self.addCleanup(main.app.dependency_overrides.clear)

            async def get():
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False),
                    base_url="http://test",
                ) as client:
                    return await client.get("/market/ideas?limit=4")

            with patch("backend.app.ngx_client.requests.get", side_effect=AssertionError("No provider requests")):
                response = asyncio.run(get())
            self.assertEqual(response.status_code, 200, response.text)
            payload = response.json()
            self.assertEqual(payload["stocks_analyzed"], 4)
            self.assertEqual({row["symbol"]: row["signal"] for row in payload["valuation_signals"]},
                             {"ACCESSCORP": "Buy", "GTCO": "Hold", "FCMB": "Hold", "UBA": "Sell"})
            self.assertTrue(all(row["peer_count"] == 3 for row in payload["valuation_signals"]))

    def test_home_peer_signals_use_current_positive_multiples(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            for symbol, sector, pe, pb, age in [
                ("ACCESSCORP", "Banks", 8, .8, 0), ("GTCO", "Banks", 10, 1, 0),
                ("FCMB", "banks", 10, 1, 0), ("UBA", "Banks", 12, 1.2, 0),
                ("WEMABANK", "Banks", 2, .1, 8), ("JAIZBANK", "Banks", -1, .3, 0),
                ("ZENITHBANK", "Banks", 10, None, 0), ("OANDO", "Energy", 1, .2, 0),
                ("JBERGER", "Property", 20, 2, 0), ("UPDC", "Property", 50, 5, 0),
                ("UHREIT", "Property", 1, .1, 0), ("SFSREIT", "Property", 2, .2, 0),
                ("UPDCREIT", "Property", 3, .3, 0), ("UNMATCHED", "Banks", 1, .1, 0),
            ]:
                # Valuation eligibility must not depend on intraday/open prices.
                db.add(Stock(symbol=symbol, sector=sector, last_price=10, open_price=None))
                db.add(FundamentalObservation(observation_key=symbol, stock_symbol=symbol,
                    source="ngxpulse", observed_at=now, inputs={"fundamentals": {
                        "pe_ratio": pe, "pb_ratio": pb, "updated_at": (now-timedelta(days=age)).isoformat()}}))
            db.commit()
            data = main.MarketIdeasOut.model_validate(main.market_ideas_payload(db, 4))
            self.assertEqual({s.symbol: s.signal for s in data.valuation_signals},
                             {"ACCESSCORP": "Buy", "GTCO": "Hold", "FCMB": "Hold", "UBA": "Sell"})
            self.assertTrue(all(s.peer_count == 3 for s in data.valuation_signals))
            self.assertEqual({s.symbol: s.peer_count for s in data.insufficient_peers},
                             {"OANDO": 0, "JBERGER": 1, "UPDC": 1})
            self.assertTrue(all(s.required_peers == 3 for s in data.insufficient_peers))

    def test_only_comparable_positive_baselines_have_growth(self):
        previous = statement(2024, metrics={"revenue": 1000, "total_equity": -10, "eps": 0})
        result = statement_history([previous, statement()])[0]
        self.assertEqual(result.yoy["revenue"], 20)
        self.assertIsNone(result.yoy["total_equity"])
        self.assertIsNone(result.yoy["eps"])
        self.assertEqual(result.period_key, "2025:0:annual:consolidated")
        for changed in [dict(currency="USD"), dict(scope="company"), dict(period_start="2024-06-01")]:
            self.assertIsNone(statement_history([statement(2024, **changed), statement()])[0].yoy["revenue"])

    def test_ytd_does_not_compare_to_standalone_quarter(self):
        current = statement(2025, quarter=3, basis="year_to_date", period_end="2025-09-30")
        prior = statement(2024, quarter=3, basis="standalone_quarter",
                          period_start="2024-07-01", period_end="2024-09-30")
        self.assertIsNone(statement_history([prior, current])[0].yoy["revenue"])

    def test_invalid_statement_rejected(self):
        for changes in [dict(metrics={"revenue": float("nan")}), dict(metrics={}),
                        dict(reviewed=False), dict(quarter=3), dict(source_url="javascript:alert(1)"),
                        dict(basis="standalone_quarter", quarter=3, period_end="2025-09-30"),
                        dict(period_end="2199-12-31")]:
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                statement(**changes)

    def test_provider_snapshot_freshness_and_missing_data(self):
        now = datetime.now(timezone.utc)
        def observation(metrics, observed=now):
            return SimpleNamespace(inputs={"fundamentals": metrics}, observed_at=observed)
        snapshot = valuation_snapshot(observation({"pb_ratio": .41, "eps": 4.28,
                                                   "updated_at": now.isoformat()}), now)
        self.assertEqual(snapshot.pb_ratio, .41)
        self.assertEqual(snapshot.freshness, "current")
        self.assertEqual(snapshot.period_basis, "unspecified_by_provider")
        self.assertEqual(valuation_snapshot(observation({}), now).freshness, "unknown")
        self.assertEqual(valuation_snapshot(observation({}, now - timedelta(days=8)), now).freshness, "stale")
        self.assertIsNone(valuation_snapshot(observation({"pb_ratio": "NaN"}), now).pb_ratio)
        self.assertIsNone(valuation_snapshot(SimpleNamespace(inputs={}, observed_at=now), now))

    def test_admin_import_and_read_without_modifying_holdings(self):
        engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        with Session(engine) as db:
            user = User(email="reviewer@example.com", password_hash="unused", is_superuser=False)
            db.add_all([user, Stock(symbol="BANK")])
            db.commit()
            holding = PortfolioHolding(user_id=user.id, stock_symbol="BANK", quantity=125, avg_purchase_price=12)
            db.add(holding)
            db.commit()
            main.app.dependency_overrides[get_db] = lambda: db
            main.app.dependency_overrides[get_current_user] = lambda: user
            self.addCleanup(main.app.dependency_overrides.clear)
            def put(url, json):
                async def request():
                    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app),
                                                 base_url="http://test") as client:
                        return await client.put(url, json=json)
                return asyncio.run(request())
            payload = statement().model_dump(mode="json")
            url = "/admin/stocks/BANK/financial-statements"
            self.assertEqual(put(url, json=payload).status_code, 403)
            user.is_superuser = True
            response = put(url, json=payload)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["statements"][0]["metrics"]["revenue"], 1200)
            payload["metrics"]["revenue"] = 1300
            self.assertEqual(put(url, json=payload).status_code, 200)
            self.assertEqual(len(list(db.scalars(select(FinancialStatement)))), 1)
            self.assertEqual(get_financials(db, "BANK").statements[0].metrics.revenue, 1300)
            db.refresh(holding)
            self.assertEqual(float(holding.quantity), 125)
            self.assertEqual(float(holding.avg_purchase_price), 12)
            self.assertEqual(put("/admin/stocks/UNKNOWN/financial-statements", json=payload).status_code, 404)
            main.app.dependency_overrides.pop(get_current_user)
            self.assertEqual(put(url, json=payload).status_code, 401)

    def test_return_last_usable_snapshot_even_after_empty_and_price_only_updates(self):
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        now = datetime.now(timezone.utc)
        with Session(engine) as db:
            db.add(Stock(symbol="BANK"))
            db.add_all([FundamentalObservation(observation_key="old", stock_symbol="BANK", source="ngxpulse",
                observed_at=now - timedelta(days=1), inputs={"fundamentals": {"pb_ratio": .41}}),
                FundamentalObservation(observation_key="empty", stock_symbol="BANK", source="ngxpulse",
                observed_at=now, inputs={"fundamentals": {"pb_ratio": None, "eps": None}}),
                FundamentalObservation(observation_key="new", stock_symbol="BANK", source="ngxpulse",
                observed_at=now, inputs={})])
            db.commit()
            result = get_financials(db, "BANK").valuation
            self.assertEqual(result.pb_ratio, .41)
            self.assertEqual(result.observed_at, now - timedelta(days=1))
