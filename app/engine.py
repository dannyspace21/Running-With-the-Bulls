"""The loop: watch positions, enforce limits, look for setups, ask the desk, place trades.

Safety rules that hold whatever Claude says:
 * a trade is written to disk before its order is sent, and every order carries a repeat-safe id
 * every position gets a stop and target at the broker as soon as it fills
 * hitting a loss limit sells everything and stops new trades for the day
 * no fresh price, no answer from Claude or no answer from Robinhood means no new trade
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from itertools import batched

from . import agents, fries, risk, strategy
from .clock import ET, is_open, next_trading_day, session
from .db import DB
from .models import Bar, OrderStatus, Research, Settings, Setup, Trade
from .robinhood import Client, LiveBroker, Market, NotConnected, RobinhoodError, Unreachable
from .sim import DemoMarket, PaperBroker

log = logging.getLogger("engine")
CONTEXT = ["SPY", "QQQ", "IWM", "XLK", "XLF", "XLE", "XLV", "XLY"]
ENTRY_WAIT = timedelta(seconds=30)
LOST_ORDER_WAIT = timedelta(seconds=90)
SCAN_EVERY = timedelta(seconds=60)
REVIEW_EVERY = timedelta(minutes=20)
DESK_REST = timedelta(minutes=10)
RESEARCH_RETRY = timedelta(minutes=15)
MAX_RESEARCH, RESEARCH_BATCH, MAX_SETUPS = 16, 4, 4
SKIP_FOR = timedelta(minutes=45)  # how long a stock the desk passed on is left alone
EXIT_WORDS = {"stop": "hit its safety stop", "target": "reached its profit target", "limit": "loss limit reached",
              "close": "end of day", "button": "you pressed Sell everything", "desk": "Claude chose to exit",
              "overnight": "left over from an earlier day", "protect": "couldn't set a safety stop",
              "outside": "sold outside this app"}


class Engine:
    def __init__(self, db: DB, client: Client, desk=None, demo: DemoMarket | None = None):
        self.db, self.client = db, client
        self.lock = asyncio.Lock()
        self.real_market, self.live_broker = Market(client), LiveBroker(client)
        self.demo_market = demo or DemoMarket()
        self.real_desk = desk or agents.Desk(db.settings, self._spend)
        self.demo_desk = agents.DemoDesk()
        self.error: str | None = None
        self.account: dict | None = None
        self._reset()

    def _reset(self) -> None:
        if getattr(self, "job", None):
            self.job.cancel()
        self.job: asyncio.Task | None = None
        self.job_name = ""
        self.cache_day = ""
        self.daily: dict[str, list[Bar]] = {}
        self.history: dict[str, list[Bar]] = {}
        self.passed: dict[str, datetime] = {}
        self.last_scan = self.last_review = self.last_research = None
        self.desk_rest: datetime | None = None  # after Claude fails, leave it alone for a while
        self.desk_error = None
        self.wake = asyncio.Event()
        if self.mode == "demo":
            self.db.clear_demo()
            for key in ("research", "halted", "lessons", "coached"):
                self.db.set(f"{key}:demo", None)

    # --- state ---

    @property
    def mode(self) -> str:
        return self.db.get("mode", "demo")

    @property
    def running(self) -> bool:
        return bool(self.db.get("running", False))

    @property
    def market(self):
        return self.demo_market if self.mode == "demo" else self.real_market

    @property
    def broker(self):
        if self.mode == "live":
            return self.live_broker
        return PaperBroker(self.market, self.db.settings, lambda: self.db.trades(self.mode))

    @property
    def desk(self):
        return self.demo_desk if self.mode == "demo" else self.real_desk

    def now(self) -> datetime:
        return self.market.now().astimezone(ET)

    def say(self, kind: str, message: str) -> None:
        self.db.event(self.now(), self.mode, kind, message)
        log.info("[%s] %s: %s", self.mode, kind, message)

    def book(self, now: datetime, buying_power: float = 0) -> risk.Book:
        day = now.date()
        return risk.Book(trades=self.db.trades(self.mode), day=str(day), buying_power=buying_power,
                         halted=self.db.get(f"halted:{self.mode}") == str(day),
                         week_start=str(day - timedelta(day.weekday())))

    def research(self, now: datetime) -> dict | None:
        r = self.db.get(f"research:{self.mode}")
        return r if r and r["day"] == str(now.date()) else None

    def _spend(self) -> None:
        key = f"ai:{datetime.now(ET).date()}"
        used = self.db.get(key, 0)
        if used >= self.db.settings().max_ai_calls_per_day:
            raise agents.AgentError("Used all of today's Claude requests (you can raise this in Settings)")
        self.db.set(key, used + 1)

    # --- controls ---

    async def set_running(self, on: bool) -> None:
        async with self.lock:
            self.db.set("running", on)
            self.say("info", "Trading started." if on else
                     "Paused. No new trades; anything already open is still watched and sold by the close.")
        self.wake.set()

    async def set_mode(self, mode: str) -> None:
        async with self.lock:
            if any(t.active for t in self.db.trades(self.mode)):
                raise ValueError("Sell everything first, then switch")
            self.db.set("running", False)
            self.db.set("mode", mode)
            self._reset()
            self.error = None
            self.say("info", {"demo": "Demo: made-up prices, no accounts needed.",
                              "paper": "Practice: real prices, pretend money.",
                              "live": "LIVE: real money in your Robinhood agentic account."}[mode])

    async def sell_everything(self) -> None:
        async with self.lock:
            self.db.set("running", False)
            self.say("warn", "Sell everything was pressed. New trades are off.")
            self._close_all("button")
        self.wake.set()

    def _close_all(self, why: str) -> None:
        for t in self.db.trades(self.mode):
            if t.state == "open":
                t.state, t.exit_reason = "closing", why
                self.db.save(t)
            elif t.state in ("submitting", "pending_entry") and not t.exit_reason:
                t.exit_reason = why  # sold as soon as we know what filled
                self.db.save(t)

    # --- main loop ---

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
                self.error = None
            except (RobinhoodError, Unreachable) as e:
                self._problem(str(e))
            except Exception:
                log.exception("tick failed")
                self._problem("Something went wrong inside the app; see the container log")
            busy = any(t.state in ("submitting", "pending_entry", "closing") or
                       (t.state == "open" and not t.protect_order) for t in self.db.trades(self.mode))
            try:
                await asyncio.wait_for(self.wake.wait(), 2 if busy or self.mode == "demo" else 10)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    def _problem(self, message: str) -> None:
        if message != self.error:
            self.say("error", message)
        self.error = message

    async def tick(self) -> None:
        async with self.lock:
            now = self.now()
            active = [t for t in self.db.trades(self.mode) if t.active]
            if not self.running and not active:
                return
            if self.mode != "demo" and not self.client.connected:
                raise NotConnected("Robinhood isn't connected")
            if is_open(now):
                await self._watch(active, now)
            await self._finish_job(now)
            if self.running:
                await self._plan(now)

    async def _watch(self, active: list[Trade], now: datetime) -> None:
        """Positions and limits. Runs even when paused, and never waits for Claude."""
        if active:
            quotes = await self.market.quotes(sorted({t.symbol for t in active}))
            for t in active:
                q = quotes.get(t.symbol)
                if q and q.bid > 0 and t.entry_price is not None:
                    t.mark = q.bid
                    self.db.save(t)
        s, book = self.db.settings(), self.book(now)
        hit = risk.loss_limit_hit(s, book)
        if hit and not book.halted:
            self.db.set(f"halted:{self.mode}", str(now.date()))
            self.say("warn", f"{hit}. Selling everything; no new trades until the next trading day.")
        if hit or book.halted:
            self._close_all("limit")
        elif risk.must_flatten(now):
            self._close_all("close")
        problem = None
        for t in self.db.trades(self.mode):
            if t.active:
                try:  # trouble with one stock must not stop the others being looked after
                    await self._advance(t, now)
                except (RobinhoodError, Unreachable) as e:
                    problem = e
        if problem:
            raise problem

    async def _advance(self, t: Trade, now: datetime) -> None:
        for _ in range(6):
            before = (t.state, t.protect_order, t.exit_order)
            await self._step(t, now)
            self.db.save(t)
            if not t.active or (t.state, t.protect_order, t.exit_order) == before:
                return

    @staticmethod
    def _ref(t: Trade, what: str) -> str:
        return str(uuid.uuid5(uuid.UUID(t.id), what))

    @staticmethod
    def _absorb(t: Trade, st: OrderStatus) -> None:
        t.sold_qty += st.filled_qty
        t.sold_value += st.filled_qty * st.avg_price
        t.fees += st.fees

    def _closed(self, t: Trade, why: str, now: datetime) -> None:
        t.state, t.exit_reason, t.closed_at = "closed", why, now
        t.mark = t.sold_value / t.sold_qty if t.sold_qty else t.mark
        self.say("win" if t.pnl >= 0 else "loss",
                 f"Sold {t.symbol} at ${t.mark or 0:.2f}: {'made' if t.pnl >= 0 else 'lost'} "
                 f"${abs(t.pnl):.2f} ({EXIT_WORDS.get(why, why)}).")

    async def _step(self, t: Trade, now: datetime) -> None:
        b = self.broker
        if t.state == "submitting":
            found = await b.find_entry(t)
            if found:
                t.entry_order, t.state = found, "pending_entry"
            elif now - t.created_at > LOST_ORDER_WAIT:
                t.state = "failed"
                self.say("error", f"The order for {t.symbol} never reached Robinhood, so it was dropped.")
        elif t.state == "pending_entry":
            st = await b.order_status(t.entry_order, t)
            if st.done:
                filled = int(st.filled_qty)
                if not filled:
                    t.state = "failed"
                    self.say("info", f"{t.symbol} wasn't bought: the price moved away ({st.state}).")
                    return
                t.qty, t.entry_price, t.fees, t.opened_at = filled, st.avg_price, st.fees, now
                t.mark = t.mark or st.avg_price
                t.state = "closing" if t.exit_reason else "open"
                self.say("buy", f"Bought {t.qty} {t.symbol} at ${t.entry_price:.2f}. "
                                f"Sells at ${t.stop:.2f} to limit the loss or ${t.target:.2f} for profit. {t.reason}")
            elif now - t.created_at > ENTRY_WAIT or t.exit_reason:
                try:
                    await b.cancel(t.entry_order)
                except RobinhoodError:
                    pass  # usually means it filled first; the next look will tell
        elif t.state == "open":
            await self._step_open(t, now, b)
        elif t.state == "closing":
            await self._step_closing(t, now, b)

    async def _step_open(self, t: Trade, now: datetime, b) -> None:
        if t.day != str(now.date()):
            t.state, t.exit_reason = "closing", "overnight"
        elif t.protect_order:
            st = await b.protect_status(t.protect_order, t)
            if st.done:
                self._absorb(t, st)
                t.protect_order, t.protect_tries = None, t.protect_tries + 1
                if t.remaining <= 0:
                    self._closed(t, st.leg, now)
                else:
                    t.protect_failures += 1
                    self.say("warn", f"The safety stop on {t.symbol} was {st.state}; setting it again.")
            elif t.mark and t.mark < t.stop * 0.99:
                t.state, t.exit_reason = "closing", "stop"  # the broker's stop should have sold by now
        elif t.protect_failures >= 3:
            t.state, t.exit_reason = "closing", "protect"
        elif t.mark and t.mark <= t.stop:
            t.state, t.exit_reason = "closing", "stop"
        else:
            try:
                t.protect_order = await b.protect(t, int(t.remaining), self._ref(t, f"protect{t.protect_tries}"))
            except RobinhoodError as e:
                t.protect_tries, t.protect_failures = t.protect_tries + 1, t.protect_failures + 1
                self.say("warn", f"Robinhood refused the safety stop on {t.symbol}: {e}")

    async def _step_closing(self, t: Trade, now: datetime, b) -> None:
        if t.protect_order:
            st = await b.protect_status(t.protect_order, t)
            if st.done:
                self._absorb(t, st)
                t.protect_order, t.protect_tries = None, t.protect_tries + 1
                if t.remaining <= 0:
                    self._closed(t, st.leg, now)
            elif self.mode != "live":
                t.protect_order = None
            else:  # shares are locked until the stop is really gone, so sell on a later pass
                await b.cancel_protect(t.protect_order)
        elif t.exit_order:
            st = await b.order_status(t.exit_order, t)
            if st.done:
                self._absorb(t, st)
                t.exit_order, t.exit_tries = None, t.exit_tries + 1
                if t.remaining <= 0:
                    self._closed(t, t.exit_reason, now)
        else:
            try:
                t.exit_order = await b.place_exit(t, t.remaining, self._ref(t, f"exit{t.exit_tries}"))
            except RobinhoodError as e:
                t.exit_tries += 1
                if await b.held(t) <= 0:
                    t.sold_value += t.remaining * (t.mark or t.entry_price)
                    t.sold_qty = t.qty
                    self._closed(t, "outside", now)
                elif t.exit_tries in (1, 5, 25):
                    self.say("error", f"Robinhood refused to sell {t.symbol}: {e}. Still trying; "
                                      "you can also sell it in the Robinhood app.")

    # --- planning: research, setups, reviews. Claude works in the background, one job at a time ---

    def _start(self, name: str, work) -> None:
        self.job_name, self.job = name, asyncio.create_task(work)

    async def _finish_job(self, now: datetime) -> None:
        if not self.job or not self.job.done():
            return
        name, job, self.job = self.job_name, self.job, None
        try:
            result = job.result()
        except (agents.AgentError, RobinhoodError, Unreachable) as e:
            if str(e) != self.desk_error:
                self.say("error", f"{e}. No new trades until this works; open positions keep their stops.")
            self.desk_error, self.desk_rest = str(e), now + DESK_REST
            return
        self.desk_error = None
        if name == "setups" and self.running:
            await self._enter(*result, now)
        elif name == "review":
            for v in result:
                for t in self.db.trades(self.mode):
                    if t.state == "open" and t.symbol == v.symbol and v.action == "exit":
                        self.say("ai", f"{t.symbol}: selling early. {v.reason}")
                        t.state, t.exit_reason = "closing", "desk"
                        self.db.save(t)

    async def _plan(self, now: datetime) -> None:
        hours = session(now)
        if not hours or now < hours[0] - timedelta(minutes=60):
            return
        if now >= hours[1]:
            await self._after_close(now)
            return
        if self.cache_day != str(now.date()):
            await self._load_history(now)
        if self.job or (self.desk_rest and now < self.desk_rest):
            return
        if not self.research(now):
            if not self.last_research or now - self.last_research > RESEARCH_RETRY:
                self.last_research = now
                self._start("research", self._do_research(now))
            return
        if not is_open(now):
            return
        if self.mode == "paper":
            days = self.db.get("paper_days", [])
            if str(now.date()) not in days:
                self.db.set("paper_days", days + [str(now.date())])
        s = self.db.settings()
        held = [t for t in self.db.trades(self.mode) if t.state == "open"]
        if not risk.entries_blocked(s, self.book(now), now) and \
                (not self.last_scan or now - self.last_scan >= SCAN_EVERY):
            self.last_scan = now
            setups, spy = await self._scan(s, now)
            if setups:
                self._start("setups", self._judge(setups, spy, now))
                return
        if held and (not self.last_review or now - self.last_review >= REVIEW_EVERY) and \
                now - min(t.opened_at for t in held) >= REVIEW_EVERY:
            self.last_review = now
            self._start("review", self._review(held, now))

    def _symbols(self) -> list[str]:
        symbols = self.db.settings().watchlist
        return symbols[:20] if self.mode == "demo" else symbols

    async def _load_history(self, now: datetime) -> None:
        today, wanted = now.date(), list(dict.fromkeys(self._symbols() + CONTEXT))
        daily = await self.market.bars(wanted, now - timedelta(days=400), "day")
        # Daily bars are stamped in UTC, so their date must be read in UTC.
        self.daily = {k: [b for b in v if b.t.astimezone(timezone.utc).date() < today] for k, v in daily.items()}
        recent = await self.market.bars(self._symbols(), now - timedelta(days=24), "5minute")
        self.history = {k: [b for b in v if b.t.astimezone(ET).date() < today] for k, v in recent.items()}
        self.passed, self.last_scan, self.last_review, self.last_research = {}, None, None, None
        self.cache_day = str(today)

    async def _do_research(self, now: datetime) -> None:
        mode, desk, market = self.mode, self.desk, self.market
        quotes = await market.quotes(self._symbols())
        ranked = sorted(((fries.signal_strength(self.daily.get(k, []), q.last), k) for k, q in quotes.items()
                         if fries.above_long_trend(self.daily.get(k, []), q.last)), reverse=True)
        picks = [k for strength, k in ranked if strength >= 1][:MAX_RESEARCH]
        lessons = self.db.get(f"lessons:{mode}") or []
        view_job = desk.market_view({"now": now, "indexes": await market.indexes(),
                                     "funds": self._recent_days(CONTEXT)})

        async def study(group):
            facts = await asyncio.gather(*(market.details(k) for k in group))
            return await desk.research({"now": now, "lessons": lessons, "stocks": [
                {"symbol": k, "last": quotes[k].last, "daily_bars": self._recent_days([k])[k]} | f
                for k, f in zip(group, facts)]})
        view, *batches = await asyncio.gather(view_job, *(study(g) for g in batched(picks, RESEARCH_BATCH)))
        found = [r for batch in batches for r in batch if r.symbol in picks]
        for r in found:
            year_high = max(b.h for b in self.daily[r.symbol][-252:])
            r.pct_below_52wk_high = max(0.0, (year_high - quotes[r.symbol].last) / year_high)
        self.db.set(f"research:{mode}", {"day": str(now.date()), "market": view.model_dump(),
                                         "stocks": [r.model_dump() for r in fries.rank(found)]})
        self.say("ai", f"Morning view ({view.regime.replace('_', ' ')}): {view.summary}")
        if view.regime == "risk_off":
            self.say("ai", "The market looks dangerous today, so no new trades will be opened.")

    def _recent_days(self, symbols: list[str], n: int = 30) -> dict:
        return {k: [[str(b.t.astimezone(timezone.utc).date()), b.o, b.h, b.l, b.c, b.v]
                    for b in self.daily.get(k, [])[-n:]] for k in symbols}

    async def _scan(self, s: Settings, now: datetime) -> tuple[list[Setup], dict]:
        research = self.research(now)
        if research["market"]["regime"] == "risk_off":
            return [], {}
        opening = session(now)[0]
        busy = {t.symbol for t in self.db.trades(self.mode) if t.active or t.day == str(now.date())}
        avoid = {r["symbol"] for r in research["stocks"] if r["direction"] == "avoid"}
        symbols = [k for k in self._symbols() if k not in busy and k not in avoid and
                   not (k in self.passed and now - self.passed[k] < SKIP_FOR)]
        bars = await self.market.bars(["SPY", *symbols], opening, "5minute")
        if s.require_market_uptrend and not strategy.market_uptrend(bars.get("SPY", []), now):
            return [], {}
        quotes = await self.market.quotes(symbols)
        found = []
        for k, q in quotes.items():
            daily = self.daily.get(k, [])
            if now - q.t <= risk.QUOTE_MAX_AGE and fries.above_long_trend(daily, q.ask):
                setup = strategy.find(k, q, bars.get(k, []), daily, self.history.get(k, []), s, now)
                if setup and risk.size(s, self.book(now, s.trading_budget), setup, q, now, 1)[0]:
                    found.append(setup)
        found.sort(key=lambda x: -x.score)
        keep = found[:MAX_SETUPS]
        return keep, {x.symbol: [[b.t.astimezone(ET).strftime("%H:%M"), b.o, b.h, b.l, b.c, b.v]
                                 for b in bars.get(x.symbol, [])] for x in keep} | {
            "SPY": [[b.t.astimezone(ET).strftime("%H:%M"), b.c, b.v] for b in bars.get("SPY", [])]}

    async def _judge(self, setups: list[Setup], bars: dict, now: datetime):
        market, desk, mode = self.market, self.desk, self.mode
        research = self.research(now)
        details = dict(zip([x.symbol for x in setups],
                           await asyncio.gather(*(market.details(x.symbol) for x in setups))))
        decisions = await desk.decide({
            "now": now, "market": research["market"], "indexes": await market.indexes(),
            "sectors_recent_days": self._recent_days(CONTEXT, 5),
            "setups": [agents.describe(x) | {"five_minute_bars": bars.get(x.symbol),
                                             "daily_bars": self._recent_days([x.symbol])[x.symbol],
                                             "research": next((r for r in research["stocks"]
                                                               if r["symbol"] == x.symbol), None)}
                       | details[x.symbol] for x in setups],
            "spy_five_minute_bars": bars.get("SPY"),
            "open_positions": [agents.describe_trade(t) for t in self.db.trades(mode) if t.active],
            "lessons": self.db.get(f"lessons:{mode}") or []})
        return setups, decisions, details

    async def _enter(self, setups: list[Setup], decisions, details: dict, now: datetime) -> None:
        """Turn approved setups into orders, re-checking everything against a fresh price."""
        by_symbol, votes = {x.symbol: x for x in setups}, {}
        for d in decisions:
            if d.symbol in by_symbol and d.symbol not in votes:
                votes[d.symbol] = d
        for k in by_symbol:
            self.passed[k] = now
        buys = []
        for k, d in votes.items():
            if d.action == "buy" and d.conviction in agents.CONVICTION:
                buys.append(d)
            else:
                self.say("ai", f"Passed on {k}. {d.reason}")
        noted = {r["symbol"]: r for r in (self.research(now) or {}).get("stocks", [])}
        order = fries.rank([Research(symbol=d.symbol, direction="long", conviction=d.conviction,
                                     risk_flags=noted.get(d.symbol, {}).get("risk_flags", []),
                                     pct_below_52wk_high=noted.get(d.symbol, {}).get("pct_below_52wk_high"))
                            for d in buys])
        s, today = self.db.settings(), now.date()
        for r in order:
            setup, d = by_symbol[r.symbol], votes[r.symbol]
            q = (await self.market.quotes([r.symbol])).get(r.symbol)
            if not q:
                continue
            if not details[r.symbol]["earnings_known"]:
                self.say("info", f"Didn't buy {r.symbol}: couldn't check when it reports results.")
                continue
            report = await self.market.next_report(details[r.symbol], today)
            past = [t for t in self.db.trades(self.mode) if t.symbol == r.symbol]
            why = await asyncio.to_thread(
                fries.entry_gate, q.ask, setup.entry, self.daily.get(r.symbol, []), today, past,
                _sessions(today, report) if report else None, s.avoid_wash_sales, lambda d0: _sessions(d0, today))
            qty = 0
            if not why:
                now = self.now()  # the checks above take time; judge price age and hours as of this moment
                book = self.book(now, await self.broker.buying_power())
                qty, why = risk.size(s, book, setup, q, now, agents.CONVICTION[d.conviction])
            if not qty:
                self.say("info", f"Claude liked {r.symbol}, but the safety rules said no: {why}.")
                continue
            t = Trade(mode=self.mode, day=str(today), symbol=r.symbol, strategy=setup.strategy, qty=qty,
                      limit=risk.entry_limit(q), stop=setup.stop, target=setup.target, reason=d.reason,
                      created_at=now)
            self.db.save(t)  # on disk first, so a crash can't lose track of an order
            try:
                t.entry_order = await self.broker.place_entry(t)
                t.state = "pending_entry"
            except RobinhoodError as e:
                t.state = "failed"
                self.say("warn", f"{r.symbol} wasn't bought. {e}")
            except Unreachable:
                self.say("warn", f"No clear answer on the {r.symbol} order; checking whether it went through.")
            self.db.save(t)
            if t.state == "pending_entry":
                await self._advance(t, now)

    async def _review(self, held: list[Trade], now: datetime):
        market, desk = self.market, self.desk
        symbols = [t.symbol for t in held]
        bars = await market.bars(["SPY", *symbols], session(now)[0], "5minute")
        news = dict(zip(symbols, await asyncio.gather(*(market.details(k) for k in symbols))))
        return await desk.review({"now": now, "positions": [
            agents.describe_trade(t) | {"five_minute_bars": [[b.t.astimezone(ET).strftime("%H:%M"), b.o, b.h, b.l,
                                                              b.c, b.v] for b in bars.get(t.symbol, [])]}
            | news[t.symbol] for t in held],
            "spy_five_minute_bars": [[b.t.astimezone(ET).strftime("%H:%M"), b.c] for b in bars.get("SPY", [])]})

    async def _after_close(self, now: datetime) -> None:
        mode, day = self.mode, str(now.date())
        if self.job or self.db.get(f"coached:{mode}") == day or not self.research(now):
            return
        self.db.set(f"coached:{mode}", day)
        self._start("coach", self._coach(now))

    async def _coach(self, now: datetime) -> None:
        mode, day = self.mode, str(now.date())
        trades = [agents.describe_trade(t) for t in self.db.trades(mode) if t.day == day and t.state == "closed"]
        out = await self.desk.coach({
            "day": day, "market": self.research(now)["market"], "trades": trades,
            "log": self.db.events(mode, 80), "earlier_lessons": self.db.get(f"lessons:{mode}") or []})
        self.db.set(f"lessons:{mode}", [x[:300] for x in out.lessons[:8]])
        self.say("ai", f"End of day: {out.review}")


def _sessions(a: date, b: date) -> int:
    """Trading days from a to b (0 on the same day)."""
    n = 0
    while a < b:
        a = next_trading_day(a)
        n += 1
    return n
