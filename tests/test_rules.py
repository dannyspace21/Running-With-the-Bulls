import asyncio
import stat
from datetime import date, datetime, timedelta

import pytest
from pydantic import ValidationError

from app import agents, fries, risk, strategy
from app.clock import ET, close_time, is_open, is_trading_day
from app.db import DB
from app.engine import Engine
from app.models import Bar, Quote, Research, Settings, Setup, Trade
from app.robinhood import Client
from app.sim import DemoMarket

NOW = datetime(2026, 12, 28, 10, 30, tzinfo=ET)


def quote(price=100.0, now=NOW, half=0.02):
    return Quote(symbol="ABC", bid=price - half, ask=price + half, last=price, t=now)


def setup(**kw):
    return Setup(**{"symbol": "ABC", "strategy": "x", "entry": 100, "stop": 99, "target": 103, "score": 2,
                    "found_at": NOW} | kw)


def trade(**kw):
    return Trade(**{"mode": "paper", "day": "2026-12-28", "symbol": "XYZ", "strategy": "x", "state": "open", "qty": 2,
                    "limit": 100, "stop": 98, "target": 105, "created_at": NOW, "entry_price": 100, "mark": 100} | kw)


def book(*trades, power=10_000, halted=False):
    return risk.Book(trades=list(trades), day="2026-12-28", buying_power=power, halted=halted, week_start="2026-12-28")


def test_calendar():
    closed = [date(2026, 12, 25), date(2027, 1, 1), date(2027, 3, 26), date(2026, 7, 3), date(2027, 11, 25),
              date(2027, 6, 18), date(2026, 12, 27)]
    assert not any(is_trading_day(d) for d in closed)
    assert is_trading_day(date(2027, 12, 31))  # New Year's Day 2028 is a Saturday
    assert close_time(date(2026, 12, 24)).hour == 13 and close_time(date(2026, 11, 27)).hour == 13
    assert is_open(NOW) and not is_open(NOW.replace(hour=16))


def test_size_respects_every_limit():
    s = Settings(trading_budget=1000, max_position=500, risk_per_trade=10, daily_loss_limit=30)
    assert risk.size(s, book(), setup(), quote(), NOW, 1)[0] == 4          # $500 per stock
    assert risk.size(s, book(), setup(stop=96, target=112), quote(), NOW, 1)[0] == 2  # $10 risk
    assert risk.size(s, book(), setup(), quote(), NOW, 5)[0] == 4          # confidence can't raise size
    assert risk.size(s, book(power=150), setup(), quote(), NOW, 1)[0] == 1  # cash
    assert risk.size(s, book(trade(qty=9, stop=99.9)), setup(), quote(), NOW, 1)[0] == 0  # budget
    # $26 already at risk on open stops leaves $4 of a $30 day
    assert risk.size(s, book(trade(qty=2, stop=87)), setup(), quote(), NOW, 1)[0] == 3


@pytest.mark.parametrize("kw", [
    {"q": quote(now=NOW - timedelta(minutes=5))}, {"q": quote(half=0.5)}, {"q": quote(price=102)},
    {"now": NOW.replace(hour=15, minute=20)}, {"now": NOW.replace(hour=9, minute=33)}, {"b": book(halted=True)},
    {"b": book(trade(symbol="ABC", qty=1))}])
def test_no_trade_when(kw):
    now = kw.get("now", NOW)
    assert risk.size(Settings(), kw.get("b", book()), setup(), kw.get("q", quote(now=now)), now, 1)[0] == 0


def test_loss_limits_count_open_and_weekly_losses():
    s = Settings(daily_loss_limit=30, weekly_loss_limit=40)
    assert risk.loss_limit_hit(s, book(trade(qty=10, mark=97))) == "Daily loss limit reached"
    monday = trade(state="closed", qty=10, sold_qty=10, sold_value=980, closed_at=NOW)
    b = risk.Book(trades=[monday, trade(qty=10, mark=98)], day="2026-12-29", buying_power=0, halted=False,
                  week_start="2026-12-28")
    assert b.day_pnl == -20 and risk.loss_limit_hit(s, b) == "Weekly loss limit reached"


def test_settings_reject_nonsense():
    for bad in ({"daily_loss_limit": 5000}, {"risk_per_trade": 31}, {"max_position": 1001}, {"watchlist": ["A B"]},
                {"weekly_loss_limit": 5}, {"trading_budget": float("nan")}, {"surprise": 1}):
        with pytest.raises(ValidationError):
            Settings(**bad)


def bars(day, prices, vol, step=5):
    t0 = datetime.combine(day, datetime.min.time(), ET).replace(hour=9, minute=30)
    return [Bar(t=t0 + timedelta(minutes=step * i), o=o, h=h, l=l, c=c, v=vol) for i, (o, h, l, c) in enumerate(prices)]


def test_opening_breakout_found_only_with_volume():
    now = NOW.replace(hour=9, minute=41)
    daily = [Bar(t=NOW - timedelta(days=30 - i), o=100, h=102, l=99, c=100, v=5e6) for i in range(30)]
    today = bars(NOW.date(), [(100, 101, 99.8, 100.9), (100.9, 101.1, 100.7, 101)], 3e5)
    days = [date(2026, 12, d) for d in (14, 15, 16, 17, 18, 21, 22, 23)]
    quiet = [b for d in days for b in bars(d, [(100, 101, 99, 100)] * 3, 1e5)]
    q = Quote(symbol="ABC", bid=101.15, ask=101.17, last=101.16, t=now)
    found = strategy.find("ABC", q, today, daily, quiet, Settings(), now)
    assert found.strategy == "opening_range" and found.stop < 101.17 < found.target
    busy = [b.model_copy(update={"v": 1e6}) for b in quiet]
    assert strategy.find("ABC", q, today, daily, busy, Settings(), now) is None


def test_friestrader_scripts_are_used():
    daily = [Bar(t=NOW, o=100, h=101, l=99, c=100, v=1)] * 20
    def gate(ask=100, past=(), earnings=None, wash=False):
        return fries.entry_gate(ask, 100, daily, NOW.date(), list(past), earnings, wash, lambda d: 1)
    assert gate() is None
    assert gate(ask=101) == "entry price gap"
    assert gate(earnings=0) == "earnings blackout" and gate(earnings=1) is None
    lost = trade(state="closed", sold_qty=2, sold_value=190, closed_at=NOW, exit_reason="stop")
    assert gate(past=[lost], wash=True) == "wash sale avoidance, sell reentry lock"
    rows = [Research(symbol=s, direction="long", conviction=c, risk_flags=f)
            for s, c, f in (("A", "medium", []), ("B", "high", ["dilution_risk"]), ("C", "high", []))]
    assert [r.symbol for r in fries.rank(rows)] == ["C", "B", "A"]


FAKE_CLAUDE = """#!/usr/bin/env python3
import json, sys, os
a = sys.argv
if a[1] == "auth": print(json.dumps({"loggedIn": True, "authMethod": "claude.ai"})); sys.exit()
schema, data = json.loads(a[a.index("--json-schema") + 1]), json.load(sys.stdin)
assert "APP_SECRET" not in os.environ and a[a.index("--tools") + 1] in ("", "WebSearch")
p = schema["properties"]
if "decisions" in p:
    assert "skeptic" in data and "technical" in data and "news_desk" in data
    out = {"decisions": [{"symbol": "ABC", "action": "buy", "conviction": "high", "reason": "ok"}]}
elif "reports" in p: out = {"reports": [{"symbol": "ABC", "verdict": "for", "points": []}]}
else: out = {"regime": "sideways"}
print(json.dumps({"is_error": False, "structured_output": out}))
"""


def test_claude_desk(tmp_path, monkeypatch):
    path = tmp_path / "claude"
    path.write_text(FAKE_CLAUDE)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("CLAUDE_BIN", str(path))
    monkeypatch.setenv("APP_SECRET", "x")
    spent = []
    desk = agents.Desk(Settings, lambda: spent.append(1))
    assert asyncio.run(agents.signed_in())["ok"]
    assert asyncio.run(desk.decide({"setups": []}))[0].action == "buy" and len(spent) == 4
    with pytest.raises(agents.AgentError):  # an answer outside the agreed choices is refused
        asyncio.run(desk.market_view({}))


def test_demo_runs_for_days_within_limits(tmp_path):
    market = DemoMarket(seed=4)
    db = DB(tmp_path)
    engine = Engine(db, Client(db, "http://x"), demo=market)
    db.set("running", True)
    s = db.settings()

    async def go():
        for day in range(6):
            t = datetime.combine(market.today, datetime.min.time(), ET).replace(hour=9, minute=25)
            while t.hour < 16 or t.minute < 5:
                market.fixed = t
                await engine.tick()
                await asyncio.sleep(0)
                b = engine.book(engine.now())
                assert b.in_use <= s.trading_budget and len(b.active) <= s.max_open_positions
                assert len(b.today) <= s.max_trades_per_day
                if engine.job:
                    await asyncio.wait([engine.job])
                t += timedelta(minutes=1)
            assert not engine.book(engine.now()).active  # nothing is held overnight
            assert engine.book(engine.now()).day_pnl > -s.daily_loss_limit * 1.5
            from app.clock import next_trading_day
            market.today = next_trading_day(market.today)
            market.days.append(market.today)
    asyncio.run(go())
    assert len(db.trades("demo")) >= 5
    assert not [e for e in db.events("demo", 1000) if e["kind"] == "error"]
