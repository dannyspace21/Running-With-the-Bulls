"""Rule-based setups drawn from published, widely used day-trading methods. Long only.

opening_range: 5-minute opening range breakout on unusually busy stocks, after Zarattini, Barbon
and Aziz (2024). We use a wider stop than the paper (a polling app can't work a stop that tight)
and a profit target, so the paper's results do not carry over.
vwap_pullback: buy a dip to the volume-weighted average price inside an uptrend.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta

from .clock import ET, session
from .models import Bar, Quote, Settings, Setup
from .risk import MAX_SPREAD_PCT

BAR = timedelta(minutes=5)
MIN_PRICE = 5.0
MIN_AVG_VOLUME = 1_000_000
MIN_ATR = 0.5


def atr(daily: list[Bar], n: int = 14) -> float | None:
    if len(daily) < n + 1:
        return None
    pairs = list(zip(daily[-n - 1:], daily[-n:]))
    return sum(max(b.h - b.l, abs(b.h - a.c), abs(b.l - a.c)) for a, b in pairs) / n


def vwap(bars: list[Bar]) -> float | None:
    vol = sum(b.v for b in bars)
    return sum((b.h + b.l + b.c) / 3 * b.v for b in bars) / vol if vol else None


def finished(bars: list[Bar], now: datetime) -> list[Bar]:
    return [b for b in bars if b.t + BAR <= now]


def relative_volume(today: list[Bar], history: list[Bar]) -> float | None:
    """Volume so far today against the same time window on recent days."""
    if not today:
        return None
    cutoff = today[-1].t.astimezone(ET).time()
    days: dict = defaultdict(float)
    for b in history:
        local = b.t.astimezone(ET)
        if local.time() <= cutoff:
            days[local.date()] += b.v
    recent = [days[d] for d in sorted(days)[-14:]]
    if len(recent) < 5 or not sum(recent):
        return None
    return sum(b.v for b in today) / (sum(recent) / len(recent))


def market_uptrend(spy_bars: list[Bar], now: datetime) -> bool:
    bars = finished(spy_bars, now)
    v = vwap(bars)
    return bool(v and bars[-1].c >= v)


def _make(symbol, name, price, dist, reward, score, now, facts) -> Setup:
    dist = max(dist, price * 0.007)
    return Setup(symbol=symbol, strategy=name, entry=price, stop=round(price - dist, 2),
                 target=round(price + reward * dist, 2), score=score, found_at=now, facts=facts)


def find(symbol: str, q: Quote, today: list[Bar], daily: list[Bar], history: list[Bar],
         s: Settings, now: datetime) -> Setup | None:
    hours = session(now)
    bars = finished(today, now)
    a = atr(daily)
    if not hours or not bars or a is None or not q.usable:
        return None
    price = q.ask
    avg_volume = sum(b.v for b in daily[-14:]) / 14
    if price < MIN_PRICE or avg_volume < MIN_AVG_VOLUME or a < MIN_ATR or q.spread_pct > MAX_SPREAD_PCT:
        return None
    rvol = relative_volume(bars, history)
    if rvol is None:
        return None
    first, last = bars[0], bars[-1]
    if first.t != hours[0]:  # the opening bar is missing, so neither setup can be judged
        return None
    vw = vwap(bars) or price
    facts = {"atr": round(a, 2), "relative_volume": round(rvol, 2), "vwap": round(vw, 2),
             "day_open": first.o, "previous_close": daily[-1].c,
             "change_pct": round((price / daily[-1].c - 1) * 100, 2)}

    if s.use_opening_range and now < hours[0] + timedelta(minutes=90):
        opening_rvol = relative_volume([first], history) or 0
        if first.c > first.o and opening_rvol >= 1 and first.h < price <= first.h + 0.15 * a:
            facts |= {"opening_range_high": first.h, "opening_relative_volume": round(opening_rvol, 2)}
            return _make(symbol, "opening_range", price, 0.25 * a, 3, opening_rvol, now, facts)

    if s.use_vwap_pullback and len(bars) >= 9 and rvol >= 1.2:
        earlier = vwap(bars[:-6]) or vw
        dip = bars[-4:-1]
        touched = min(b.l for b in dip) <= vw + 0.1 * a
        held = min(b.c for b in dip) >= vw - 0.1 * a
        bounced = last.c > vw and last.c > bars[-2].h and last.c > last.o
        was_strong = max(b.h for b in bars) >= first.o + 0.5 * a
        if vw > earlier and touched and held and bounced and was_strong and vw < price <= vw + 0.4 * a:
            dist = price - (min(b.l for b in dip) - 0.05 * a)
            if dist <= 0.75 * a:
                return _make(symbol, "vwap_pullback", price, dist, 2, rvol, now, facts)
    return None
