"""Shared data shapes. Settings limits are enforced in app/risk.py, never by the AI."""
from __future__ import annotations

import re
import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Mode = Literal["demo", "paper", "live"]

DEFAULT_WATCHLIST = (
    "AAPL MSFT NVDA AMD TSLA META AMZN GOOGL NFLX AVGO MU INTC QCOM TSM ORCL CRM ADBE UBER SHOP PLTR "
    "SOFI HOOD COIN MSTR RIVN F GM NIO BABA PYPL SNAP PINS RBLX DKNG AFRM UPST SMCI ARM MRVL DELL "
    "BAC C WFC JPM XOM CVX OXY FCX CLF AAL DAL UAL CCL NCLH DIS NKE PFE MRNA T VZ"
).split()


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trading_budget: float = Field(1000, ge=50, le=1_000_000)
    daily_loss_limit: float = Field(30, ge=1, le=100_000)
    max_position: float = Field(300, ge=10, le=1_000_000)
    risk_per_trade: float = Field(10, ge=1, le=50_000)
    max_open_positions: int = Field(4, ge=1, le=20)
    max_trades_per_day: int = Field(6, ge=1, le=50)
    use_opening_range: bool = True
    use_vwap_pullback: bool = True
    require_market_uptrend: bool = True
    ai_model: Literal["opus", "sonnet", "haiku"] = "opus"
    max_ai_calls_per_day: int = Field(120, ge=5, le=500)
    weekly_loss_limit: float = Field(60, ge=1, le=500_000)
    paper_days_before_live: int = Field(10, ge=0, le=60)
    avoid_wash_sales: bool = False
    watchlist: list[str] = Field(default_factory=lambda: list(DEFAULT_WATCHLIST), min_length=1, max_length=100)

    @field_validator("watchlist")
    @classmethod
    def clean_symbols(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for s in v:
            s = s.strip().upper()
            if not re.fullmatch(r"[A-Z]{1,5}(\.[A-Z])?", s):
                raise ValueError(f"'{s[:12]}' is not a valid ticker")
            if s not in out:
                out.append(s)
        return out

    @model_validator(mode="after")
    def consistent(self) -> "Settings":
        if self.daily_loss_limit > self.trading_budget:
            raise ValueError("Daily loss limit can't be more than the trading budget")
        if self.weekly_loss_limit < self.daily_loss_limit:
            raise ValueError("Weekly loss limit can't be less than the daily loss limit")
        if self.max_position > self.trading_budget:
            raise ValueError("Most per stock can't be more than the trading budget")
        if self.risk_per_trade > self.daily_loss_limit:
            raise ValueError("Risk per trade can't be more than the daily loss limit")
        return self


class Bar(BaseModel):
    t: datetime  # start of the bar, timezone-aware
    o: float
    h: float
    l: float
    c: float
    v: float


class Quote(BaseModel):
    symbol: str
    bid: float
    ask: float
    last: float
    t: datetime

    @property
    def usable(self) -> bool:
        return self.bid > 0 and self.ask >= self.bid

    @property
    def spread_pct(self) -> float:
        return (self.ask - self.bid) / ((self.ask + self.bid) / 2) if self.usable else 1.0


class Setup(BaseModel):
    """A rule-based trade idea. The AI may accept or reject it but can't invent one."""
    symbol: str
    strategy: str
    entry: float
    stop: float
    target: float
    score: float
    found_at: datetime
    facts: dict = {}


class Trade(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    mode: Mode
    day: str
    symbol: str
    strategy: str
    # submitting -> pending_entry -> open -> closing -> closed (or failed)
    state: Literal["submitting", "pending_entry", "open", "closing", "closed", "failed"] = "submitting"
    qty: int
    limit: float
    stop: float
    target: float
    reason: str = ""
    created_at: datetime
    entry_order: str | None = None
    entry_cancel_requested: bool = False
    entry_price: float | None = None
    opened_at: datetime | None = None
    protect_order: str | None = None
    protect_tries: int = 0
    protect_failures: int = 0
    exit_order: str | None = None
    exit_tries: int = 0
    exit_reason: str = ""
    sold_qty: float = 0
    sold_value: float = 0
    fees: float = 0
    mark: float | None = None
    closed_at: datetime | None = None

    @property
    def active(self) -> bool:
        return self.state not in ("closed", "failed")

    @property
    def remaining(self) -> float:
        return 0 if self.entry_price is None else self.qty - self.sold_qty

    @property
    def pnl(self) -> float:
        if self.entry_price is None:
            return 0.0
        mark = self.mark or self.entry_price
        return self.sold_value + self.remaining * mark - self.qty * self.entry_price - self.fees

    @property
    def cost(self) -> float:
        """Dollars tied up, counting an entry that hasn't filled yet at its limit."""
        if not self.active:
            return 0.0
        return self.qty * self.limit if self.entry_price is None else self.remaining * self.entry_price

    @property
    def open_risk(self) -> float:
        """Further loss from the current mark if the stop is hit."""
        if not self.active:
            return 0.0
        if self.entry_price is None:
            return self.qty * max(0.0, self.limit - self.stop)
        return self.remaining * max(0.0, (self.mark or self.entry_price) - self.stop)


class Research(BaseModel):
    """One stock's morning write-up, in FriesTrader's thesis format."""
    symbol: str
    direction: Literal["long", "avoid"]
    conviction: Literal["high", "medium", "low"]
    thesis: str = ""
    counter_case: str = ""
    risk_flags: list[str] = []
    pct_below_52wk_high: float | None = None


class OrderStatus(BaseModel):
    done: bool
    filled_qty: float = 0
    avg_price: float = 0
    fees: float = 0
    state: str = ""
    leg: str = ""  # for protective orders: "stop" or "target"
