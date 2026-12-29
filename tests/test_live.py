"""The live-order path against the stand-in Robinhood."""
import asyncio
import time
from datetime import datetime, timedelta

import pytest

from app import agents
from app.clock import ET
from app.db import DB
from app.engine import Engine
from app.models import Bar, Settings, Setup
from app.robinhood import Client, RobinhoodError
from tests.fake_robinhood import FakeRobinhood


@pytest.fixture
def world(tmp_path):
    fake, db = FakeRobinhood(), DB(tmp_path)
    db.set("robinhood_token", {"access": "good", "refresh": "r1", "expires": time.time() + 3600,
                               "client_id": "c", "endpoint": "https://api.robinhood.com/oauth2/token/"})
    db.set("mode", "live")
    db.set("running", True)
    engine = Engine(db, Client(db, "http://127.0.0.1:8000/oauth/callback", fake.transport()))
    engine.real_market.now = lambda: fake.now
    fake.price["ABC"] = 50.0
    engine.daily["ABC"] = [Bar(t=fake.now - timedelta(days=30 - i), o=49, h=51, l=48, c=49.5, v=5e6) for i in range(30)]
    engine._plan = nothing  # these tests drive entries directly
    return fake, engine


async def nothing(now):
    return None


def buy(engine, fake, **over):
    setup = Setup(symbol="ABC", strategy="opening_range", entry=50.01, stop=49.0, target=53.0, score=2,
                  found_at=fake.now, **over)
    decision = agents.Decision(symbol="ABC", action="buy", conviction="high", reason="test")
    details = {"ABC": {"earnings": [], "earnings_known": True}}
    return engine._enter([setup], [decision], details, engine.now())


def ticks(engine, n=1):
    async def go():
        for _ in range(n):
            await engine.tick()
    asyncio.run(go())


def only(engine):
    trades = engine.db.trades("live")
    assert len(trades) == 1
    return trades[0]


def test_buy_is_protected_then_target_fills(world):
    fake, engine = world
    asyncio.run(buy(engine, fake))
    t = only(engine)
    assert t.state == "open" and t.protect_order and t.qty == fake.held["ABC"]
    assert t.qty * t.limit <= 300 and t.qty * (t.limit - t.stop) <= 10
    oco = fake.named("place_advanced_order")[0]
    assert (oco["stop_loss_stop_price"], oco["take_profit_limit_price"], oco["account_number"]) == \
        ("49.00", "53.00", "AGENT0002")
    fake.hit(fake.ocos["a0"], "target", 53.0)
    ticks(engine)
    t = only(engine)
    assert (t.state, t.exit_reason) == ("closed", "target")
    assert t.pnl == pytest.approx(t.qty * 3 - 0.01)


def test_loss_limit_cancels_stop_first_and_sells_even_when_paused(world):
    fake, engine = world
    engine.db.set("settings", Settings(daily_loss_limit=10, risk_per_trade=10).model_dump())
    asyncio.run(buy(engine, fake))
    engine.db.set("running", False)
    qty = only(engine).qty
    fake.price["ABC"] = 50 - 10.5 / qty  # broker stop at 49 hasn't fired in this fake
    ticks(engine, 4)
    t = only(engine)
    assert (t.state, t.exit_reason) == ("closed", "limit") and fake.held["ABC"] == 0
    assert engine.book(engine.now()).halted
    engine.db.set("running", True)
    fake.price["ABC"] = 50.0
    asyncio.run(buy(engine, fake))
    assert len(engine.db.trades("live")) == 1


def test_lost_reply_is_found_and_never_bought_twice(world):
    fake, engine = world
    fake.lose_reply.add("place_equity_order")
    asyncio.run(buy(engine, fake))
    assert only(engine).state == "submitting"
    ticks(engine)
    t = only(engine)
    assert t.state == "open" and t.protect_order and len(fake.orders) == 1


def test_order_that_never_arrived_is_dropped(world):
    fake, engine = world
    fake.lose_reply.add("review_equity_order")
    asyncio.run(buy(engine, fake))
    fake.now += timedelta(seconds=100)
    ticks(engine)
    assert only(engine).state == "failed" and not fake.orders


def test_partial_fill_is_cancelled_and_only_bought_shares_protected(world):
    fake, engine = world
    fake.fill_qty = 2
    asyncio.run(buy(engine, fake))
    fake.now += timedelta(seconds=31)
    ticks(engine, 2)
    t = only(engine)
    assert t.state == "open" and t.qty == 2 and fake.named("place_advanced_order")[0]["quantity"] == "2"


def test_position_is_sold_when_a_stop_cannot_be_set(world):
    fake, engine = world
    fake.refuse["place_advanced_order"] = "no"
    asyncio.run(buy(engine, fake))
    ticks(engine, 5)
    t = only(engine)
    assert (t.state, t.exit_reason) == ("closed", "protect") and fake.held["ABC"] == 0


def test_lost_replies_on_stop_and_sale_do_not_double_up(world):
    fake, engine = world
    fake.lose_reply.add("place_advanced_order")
    with pytest.raises(Exception):
        asyncio.run(buy(engine, fake))
    ticks(engine)
    assert len(fake.ocos) == 1 and only(engine).protect_order
    asyncio.run(engine.sell_everything())
    fake.lose_reply.add("place_equity_order")
    for _ in range(4):
        try:
            ticks(engine)
        except Exception:
            pass
    assert only(engine).state == "closed" and fake.held["ABC"] == 0
    assert len([o for o in fake.orders.values() if o["side"] == "sell"]) == 1


def test_sold_by_hand_in_robinhood(world):
    fake, engine = world
    asyncio.run(buy(engine, fake))
    fake.cancel_advanced_order("x", "a0")
    fake.held["ABC"] = 0
    fake.refuse = {"place_advanced_order": "no shares", "place_equity_order": "no shares"}
    ticks(engine, 6)
    assert (only(engine).state, only(engine).exit_reason) == ("closed", "outside")


def test_end_of_day_and_broker_warning(world):
    fake, engine = world
    asyncio.run(buy(engine, fake))
    fake.now = datetime(2026, 12, 28, 15, 51, tzinfo=ET)
    ticks(engine, 4)
    assert (only(engine).state, only(engine).exit_reason) == ("closed", "close")


def test_robinhood_warning_blocks_the_order(world):
    fake, engine = world
    fake.alert = "PDT_WARNING"
    asyncio.run(buy(engine, fake))
    assert only(engine).state == "failed" and not fake.orders


def test_price_run_up_blocks_the_order(world):
    fake, engine = world
    fake.price["ABC"] = 50.6
    asyncio.run(buy(engine, fake))
    assert not engine.db.trades("live") and not fake.orders


def test_restart_picks_up_open_trades(world):
    fake, engine = world
    asyncio.run(buy(engine, fake))
    again = Engine(engine.db, engine.client)
    again.real_market.now = lambda: fake.now
    again._plan = nothing
    fake.hit(fake.ocos["a0"], "stop", 48.9)
    ticks(again)
    assert (only(again).state, only(again).exit_reason) == ("closed", "stop")


def test_sign_in_refresh_and_tool_fence(world):
    fake, engine = world
    c = engine.client

    async def go():
        fake.expire_token = True
        fake.sse = True
        assert (await engine.live_broker.summary())["buying_power"] == 1000  # never the borrowed figure
        assert fake.token_form["grant_type"] == "refresh_token"
        with pytest.raises(RobinhoodError):
            await c.call("place_option_order")
        url = await c.start_login()
        assert url.startswith("https://robinhood.com/oauth?") and "S256" in url
        with pytest.raises(RobinhoodError):
            await c.finish_login("code", "wrong")
        await c.finish_login("code", c.pending["state"])
        assert fake.token_form["code_verifier"]
        with pytest.raises(RobinhoodError):
            await c.finish_login("code", "again")
    asyncio.run(go())


