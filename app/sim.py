"""Pretend money: PaperBroker fills orders against whatever quotes the market gives.
DemoMarket makes up prices so the app can be explored before anything is connected."""
from __future__ import annotations

import random
import time as clock
from datetime import date, datetime, timedelta

from .clock import ET, next_trading_day, session
from .models import Bar, OrderStatus, Quote, Settings, Trade

SLIPPAGE = 0.0003  # each side, on top of paying the bid/ask spread


class PaperBroker:
    """Fills are written into the order id, so a restart loses nothing."""

    def __init__(self, market, settings, trades):
        self.market, self.settings, self.trades = market, settings, trades

    async def buying_power(self) -> float:
        s: Settings = self.settings()
        return max(0.0, s.trading_budget - sum(t.cost for t in self.trades()))

    async def _quote(self, t: Trade) -> Quote:
        return (await self.market.quotes([t.symbol]))[t.symbol]

    async def place_entry(self, t: Trade) -> str:
        price = min(t.limit, (await self._quote(t)).ask * (1 + SLIPPAGE))
        return f"sim|{t.qty}|{price:.4f}"

    async def find_entry(self, t: Trade) -> None:
        return None

    async def order_status(self, order_id: str, t: Trade) -> OrderStatus:
        _, qty, price = order_id.split("|")
        return OrderStatus(done=True, filled_qty=float(qty), avg_price=float(price), state="filled")

    async def cancel(self, order_id: str) -> None:
        pass

    async def protect(self, t: Trade, qty: int, ref: str) -> str:
        return "sim-protect"

    async def protect_status(self, order_id: str, t: Trade) -> OrderStatus:
        q = await self._quote(t)
        if q.bid <= t.stop:
            return OrderStatus(done=True, filled_qty=t.remaining, avg_price=q.bid * (1 - SLIPPAGE),
                               state="filled", leg="stop")
        if q.bid >= t.target:
            return OrderStatus(done=True, filled_qty=t.remaining, avg_price=t.target, state="filled", leg="target")
        return OrderStatus(done=False, state="confirmed")

    async def cancel_protect(self, order_id: str) -> None:
        pass

    async def place_exit(self, t: Trade, qty: float, ref: str) -> str:
        return f"sim|{qty}|{(await self._quote(t)).bid * (1 - SLIPPAGE):.4f}"

    async def held(self, t: Trade) -> float:
        return t.remaining


class DemoMarket:
    """Random prices on a sped-up clock. Results here say nothing about real trading."""
    SPEED = 30  # one real second is 30 market seconds

    def __init__(self, seed: int | None = None):
        self.rng = random.Random(seed)
        self.days: list[date] = []
        self.paths: dict[tuple[str, date], list[tuple[float, float]]] = {}
        self.last: dict[str, float] = {}
        d = date.today() - timedelta(days=45)
        end = date.today()
        while d < end:
            d = next_trading_day(d)
            self.days.append(d)
        self.today = self.days[-1]
        self.started = clock.monotonic()
        self.fixed: datetime | None = None  # tests set this

    def now(self) -> datetime:
        if self.fixed:
            return self.fixed
        opening, closing = session(datetime.combine(self.today, datetime.min.time().replace(hour=12), ET))
        t = opening + timedelta(seconds=(clock.monotonic() - self.started) * self.SPEED)
        if t >= closing + timedelta(minutes=2):
            self.today = next_trading_day(self.today)
            self.days.append(self.today)
            self.started = clock.monotonic()
            return self.now()
        return t

    def _path(self, symbol: str, day: date) -> list[tuple[float, float]]:
        """(price, volume) for each minute; days are built in order so prices join up."""
        if (symbol, day) not in self.paths:
            r = self.rng
            price = self.last.setdefault(symbol, r.uniform(15, 90))
            busy = r.random() < 0.3
            drift = r.gauss(0.00005 if busy else 0, 0.00008)
            price *= 1 + r.gauss(0, 0.008)
            swing, volume = r.uniform(0.0007, 0.0012), r.uniform(20_000, 50_000) * (2.5 if busy else 1)
            if symbol == "SPY":
                drift, swing = abs(drift) / 2, 0.0003
            path = []
            for m in range(390):
                price = max(6.0, price * (1 + drift * (1 if m < 150 else 0.2) + r.gauss(0, swing)))
                path.append((price, volume * (3 if m < 10 else 1) * r.uniform(0.6, 1.4)))
            self.last[symbol] = price
            self.paths[symbol, day] = path
        return self.paths[symbol, day]

    def _ensure(self, symbol: str, days: list[date]) -> None:
        for d in days:
            if d <= self.today:
                self._path(symbol, d)

    async def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        now, out = self.now(), {}
        minute = max(0, min(389, int((now - session(now)[0]).total_seconds() // 60)))
        for s in symbols:
            self._ensure(s, self.days)
            p = self._path(s, self.today)[minute][0]
            half = max(0.005, p * 0.0002)
            out[s] = Quote(symbol=s, bid=round(p - half, 2), ask=round(p + half, 2), last=round(p, 2), t=now)
        return out

    async def bars(self, symbols: list[str], start: datetime, interval: str) -> dict[str, list[Bar]]:
        now, out = self.now(), {}
        n = 390 if interval == "day" else 5
        for s in symbols:
            self._ensure(s, self.days)
            rows = []
            for d in self.days:
                if d < start.date() or d > self.today or (interval == "day" and d == self.today):
                    continue
                path, opening = self._path(s, d), session(datetime.combine(d, datetime.min.time(), ET) + timedelta(hours=12))[0]
                for i in range(0, 390, n):
                    t = opening + timedelta(minutes=i)
                    if t > now:
                        break
                    part = path[i:i + n]
                    ps = [p for p, _ in part]
                    rows.append(Bar(t=t, o=ps[0], h=max(ps), l=min(ps), c=ps[-1], v=sum(v for _, v in part)))
            out[s] = rows
        return out

    async def details(self, symbol: str) -> dict:
        return {"fundamentals": {}, "news": [], "earnings": [], "earnings_known": True, "order_book": {}}

    async def next_report(self, details: dict, today: date) -> None:
        return None

    async def indexes(self) -> list[dict]:
        return []

