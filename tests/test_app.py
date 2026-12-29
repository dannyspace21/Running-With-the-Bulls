"""A practice morning from research to purchase, and the dashboard's own locks."""
import asyncio
import time
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from app import agents
from app.clock import ET
from app.db import DB
from app.engine import CONTEXT, Engine
from app.main import make_app
from app.models import Research, Settings
from app.robinhood import Client
from tests.fake_robinhood import FakeRobinhood

TOKEN = {"access": "good", "refresh": "r", "expires": time.time() + 1e9, "client_id": "c",
         "endpoint": "https://api.robinhood.com/oauth2/token/"}


class ScriptedDesk:
    regime, direction, fail = "neutral", "long", False

    async def market_view(self, data):
        assert data["indexes"][0]["symbol"] == "VIX" and len(data["funds"]["SPY"]) == 30
        return agents.MarketView(regime=self.regime, summary="ok", events_today=[])

    async def research(self, data):
        assert data["stocks"][0]["news"][0]["title"] == "Big contract"
        # today's unfinished daily bar must not leak into history
        assert data["stocks"][0]["daily_bars"][-1][0] == "2026-12-27"
        return [Research(symbol=x["symbol"], direction=self.direction, conviction="high") for x in data["stocks"]]

    async def decide(self, data):
        if self.fail:
            raise agents.AgentError("plan limit reached")
        assert data["setups"][0]["research"]["conviction"] == "high" and data["setups"][0]["five_minute_bars"]
        return [agents.Decision(symbol="ABC", action="buy", conviction="medium", reason="why"),
                agents.Decision(symbol="HACK", action="buy", conviction="high", reason="not a setup")]


@pytest.fixture
def morning(tmp_path):
    fake, db, desk = FakeRobinhood(), DB(tmp_path), ScriptedDesk()
    fake.now = datetime(2026, 12, 28, 9, 41, tzinfo=ET).astimezone(fake.now.tzinfo)
    fake.price = {k: 100.0 for k in ["ABC", *CONTEXT]}
    db.set("robinhood_token", TOKEN)
    db.set("mode", "paper")
    db.set("running", True)
    db.set("settings", Settings(watchlist=["ABC"]).model_dump())
    engine = Engine(db, Client(db, "x", fake.transport()), desk=desk)
    engine.real_market.now = lambda: fake.now

    async def go():
        for _ in range(6):
            await engine.tick()
            if engine.job:
                await asyncio.wait([engine.job])
    return fake, engine, desk, lambda: asyncio.run(go())


def test_practice_buys_with_real_prices_and_sends_no_orders(morning):
    fake, engine, _, go = morning
    go()
    (t,) = engine.db.trades("paper")
    assert t.symbol == "ABC" and t.state == "open" and t.entry_price > 100
    assert not {n for n, _ in fake.calls} & {"place_equity_order", "place_advanced_order", "review_equity_order"}
    assert engine.db.get("paper_days") == ["2026-12-28"]


@pytest.mark.parametrize("change", [("regime", "risk_off"), ("direction", "avoid"), ("fail", True)])
def test_claude_can_hold_back_a_trade(morning, change):
    _, engine, desk, go = morning
    setattr(desk, *change)
    go()
    assert not engine.db.trades("paper")


def test_no_trade_on_results_day_or_unknown_date(morning):
    fake, engine, _, go = morning
    fake.report = "2026-12-28"
    go()
    assert not engine.db.trades("paper")
    engine.passed, engine.last_scan = {}, None
    fake.refuse["get_earnings_results"] = "down"
    go()
    assert not engine.db.trades("paper")


def test_dashboard_locks(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_BIN", "/nonexistent")
    with TestClient(make_app(tmp_path)) as web:
        assert web.get("/api/status").status_code == 401
        assert web.post("/api/run", json={"on": True}).status_code == 401
        assert web.post("/api/login", json={"password": "short"}).status_code == 400
        assert web.post("/api/login", json={"password": "long enough pw"}).status_code == 200
        assert web.get("/api/status").json()["mode"] == "demo"
        assert web.post("/api/run", json={"on": True}, headers={"Origin": "https://evil.example"}).status_code == 403
        assert "Not ready" in web.post("/api/mode", json={"mode": "live", "confirm": "TRADE REAL MONEY"}).json()["detail"]
        assert web.post("/api/mode", json={"mode": "paper"}).status_code == 400
        bad = web.post("/api/settings", json=Settings().model_dump() | {"daily_loss_limit": 9999})
        assert bad.status_code == 400 and "budget" in bad.json()["detail"]
        assert web.post("/api/settings", json=Settings(trading_budget=2000).model_dump()).status_code == 200
        assert web.get("/api/status").json()["settings"]["trading_budget"] == 2000
        assert web.get("/oauth/callback?code=x&state=y").text.count("didn't work")
        web.cookies.clear()
        for _ in range(8):
            assert web.post("/api/login", json={"password": "wrong password"}).status_code == 403
        assert web.post("/api/login", json={"password": "long enough pw"}).status_code == 429
