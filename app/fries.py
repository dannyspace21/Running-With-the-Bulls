"""Runs FriesTrader's own rule scripts (app/friestrader, MIT, unmodified) inside this app."""
from __future__ import annotations

import json
import subprocess
import sys
from datetime import date
from pathlib import Path

from .friestrader.rank_candidates import sort_key
from .models import Bar, Research, Trade

FOLDER = Path(__file__).parent / "friestrader"

# FriesTrader's thresholds, with the ones tuned for multi-week holds adapted to same-day trades.
PRICE_MOVE_60D = 0.10
VOLUME_SPIKE = 2.0
NEAR_52WK = 0.03
MAX_PRICE_GAP = 0.005      # theirs: 3% overnight; ours is minutes after the approval
MAX_EXTENSION = 0.15       # theirs: 10%; busy breakout stocks sit further above their average
EARNINGS_BLACKOUT_DAYS = 0  # theirs: 5; we never hold overnight, so only report day matters
REENTRY_DAYS = 5
WASH_SALE_DAYS = 30


def rank(items: list[Research]) -> list[Research]:
    return sorted(items, key=lambda r: sort_key(r.model_dump()))


def above_long_trend(daily: list[Bar], price: float) -> bool:
    """Their 200-day moving average filter; skipped when a stock has less history."""
    closes = [b.c for b in daily[-200:]]
    return len(closes) < 200 or price >= sum(closes) / len(closes)


def signal_strength(daily: list[Bar], price: float) -> float:
    """Their signal gate: how far past the nearest threshold a stock is (1 or more qualifies)."""
    if len(daily) < 30:
        return 0.0
    base = daily[-42].c if len(daily) >= 42 else daily[0].c  # 60 calendar days is about 42 sessions
    year = daily[-252:]
    high, low = max(b.h for b in year), min(b.l for b in year)
    avg_volume = sum(b.v for b in daily[-30:]) / 30
    near = max(min(abs(high - price) / high, abs(price - low) / low), 0.001)
    return max(abs(price - base) / base / PRICE_MOVE_60D,
               daily[-1].v / avg_volume / VOLUME_SPIKE if avg_volume else 0,
               NEAR_52WK / near)


def entry_gate(ask: float, approved_price: float, daily: list[Bar], today: date, past: list[Trade],
               earnings_in: int | None, wash_sales: bool, sessions_since) -> str | None:
    """Run their entry_gate.py. Returns what blocks the buy, or None. Fails closed."""
    sold = [t for t in past if t.state == "closed" and t.closed_at and t.entry_price]
    args = ["--fresh-ask", ask, "--thesis-price", approved_price, "--entry-price-gap-max-pct", MAX_PRICE_GAP,
            "--daily-closes", ",".join(str(b.c) for b in daily[-20:]), "--max-extension-pct", MAX_EXTENSION,
            "--today", today, "--earnings-blackout-trading-days", EARNINGS_BLACKOUT_DAYS]
    if earnings_in is not None:
        args += ["--trading-days-until-earnings", earnings_in]
    if wash_sales:
        losses = [str(t.closed_at.date()) for t in sold if t.pnl < 0]
        args += ["--wash-sale-enabled", "--wash-sale-lookback-days", WASH_SALE_DAYS,
                 "--loss-sale-dates", ",".join(losses)]
    last = max(sold, key=lambda t: t.closed_at, default=None)
    if last and (since := sessions_since(last.closed_at.date())) < REENTRY_DAYS:
        reason = {"stop": "stop_loss", "target": "take_profit"}.get(last.exit_reason, "exit_existing")
        args += ["--last-sell-reason", reason, "--last-sell-price", last.sold_value / last.qty,
                 "--last-sell-date", last.closed_at.date(), "--last-sell-was-gain", str(last.pnl > 0).lower(),
                 "--reentry-lock-max-trading-days", REENTRY_DAYS, "--trading-days-since-sell", since]
    try:
        run = subprocess.run([sys.executable, "-I", str(FOLDER / "entry_gate.py"), *map(str, args)],
                             capture_output=True, text=True, timeout=10)
        result = json.loads(run.stdout)
        return None if result["passed"] is True else ", ".join(result["blocking_conditions"]).replace("_", " ")
    except (OSError, subprocess.SubprocessError, ValueError, KeyError):
        return "FriesTrader entry check could not run"
