"""The hard limits. Pure functions, no AI input beyond a multiplier that can only shrink a trade."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from math import floor

from .clock import ET, session
from .models import Quote, Settings, Setup, Trade

FLATTEN_BEFORE_CLOSE = timedelta(minutes=10)
LAST_ENTRY_BEFORE_CLOSE = timedelta(minutes=45)
MAX_SPREAD_PCT = 0.003
MIN_STOP_PCT = 0.005
QUOTE_MAX_AGE = timedelta(seconds=90)
LIMIT_OVER_ASK = 0.0005


@dataclass
class Book:
    """Where the account stands right now, for the current mode and day."""
    trades: list[Trade]
    day: str
    buying_power: float
    halted: bool
    week_start: str = ""

    @property
    def active(self) -> list[Trade]:
        return [t for t in self.trades if t.active]

    @property
    def today(self) -> list[Trade]:
        return [t for t in self.trades if t.day == self.day and t.state != "failed"]

    @property
    def day_pnl(self) -> float:
        return self._pnl_since(self.day)

    @property
    def week_pnl(self) -> float:
        return self._pnl_since(self.week_start or self.day)

    def _pnl_since(self, day: str) -> float:
        closed = [t for t in self.trades if t.state == "closed" and
                  t.closed_at and str(t.closed_at.astimezone(ET).date()) >= day]
        return sum(t.pnl for t in closed + self.active)

    @property
    def in_use(self) -> float:
        return sum(t.cost for t in self.active)

    @property
    def open_risk(self) -> float:
        return sum(t.open_risk for t in self.active)


def loss_limit_hit(s: Settings, book: Book) -> str | None:
    if book.day_pnl <= -s.daily_loss_limit:
        return "Daily loss limit reached"
    if book.week_pnl <= -s.weekly_loss_limit:
        return "Weekly loss limit reached"
    return None


def loss_room(s: Settings, book: Book) -> float:
    """What a new trade may lose if every open stop is hit too, without passing either limit."""
    return min(s.daily_loss_limit + book.day_pnl, s.weekly_loss_limit + book.week_pnl) - book.open_risk


def must_flatten(now: datetime) -> bool:
    hours = session(now)
    return bool(hours and hours[1] - FLATTEN_BEFORE_CLOSE <= now < hours[1])


def entries_blocked(s: Settings, book: Book, now: datetime) -> str | None:
    """Why no new trade may be opened, or None."""
    hours = session(now)
    if not hours or not hours[0] + timedelta(minutes=5) <= now < hours[1] - LAST_ENTRY_BEFORE_CLOSE:
        return "Outside the hours for new trades"
    if book.halted:
        return "Loss limit reached; new trades are off until the next trading day"
    if hit := loss_limit_hit(s, book):
        return hit
    if len(book.active) >= s.max_open_positions:
        return "Already holding the most stocks allowed at once"
    if len(book.today) >= s.max_trades_per_day:
        return "Reached the most trades allowed for today"
    return None


def entry_limit(q: Quote) -> float:
    return round(q.ask * (1 + LIMIT_OVER_ASK) + 0.005, 2)


def size(s: Settings, book: Book, setup: Setup, q: Quote, now: datetime, conviction: float) -> tuple[int, str]:
    """Whole shares to buy (0 with a reason when the trade isn't allowed)."""
    blocked = entries_blocked(s, book, now)
    if blocked:
        return 0, blocked
    if any(t.symbol == setup.symbol for t in book.active):
        return 0, "Already holding this stock"
    if not q.usable or now - q.t > QUOTE_MAX_AGE:
        return 0, "No fresh price"
    if q.spread_pct > MAX_SPREAD_PCT:
        return 0, "Gap between buy and sell price is too wide"
    limit = entry_limit(q)
    per_share = limit - setup.stop
    if per_share < limit * MIN_STOP_PCT:
        return 0, "Price is too close to the stop"
    if setup.target - limit < per_share:
        return 0, "Price ran too far; reward no longer covers the risk"
    risk = min(s.risk_per_trade * max(0.0, min(1.0, conviction)), loss_room(s, book))
    dollars = min(s.max_position, s.trading_budget - book.in_use, book.buying_power)
    qty = floor(min(risk / per_share, dollars / limit) + 1e-9)
    if qty >= 1:
        return qty, ""
    if risk < per_share:
        return 0, "One share would risk more than today's limits allow"
    return 0, "One share costs more than the money available for a trade"
