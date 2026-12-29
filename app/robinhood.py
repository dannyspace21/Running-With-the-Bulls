"""Robinhood through its official Agentic Trading MCP server: sign-in, market data, orders.

Only this module holds the sign-in, and it can only call the tools in ALLOWED. Claude never gets it.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import itertools
import json
import logging
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .db import DB
from .models import Bar, OrderStatus, Quote, Trade

log = logging.getLogger("robinhood")
MCP_URL = "https://agent.robinhood.com/mcp/trading"
METADATA = ("https://agent.robinhood.com/.well-known/oauth-protected-resource",
            "https://agent.robinhood.com/.well-known/oauth-authorization-server")
PROTOCOL = "2025-06-18"
READS = {"get_accounts", "get_portfolio", "get_equity_quotes", "get_equity_historicals", "get_equity_fundamentals",
         "get_equity_news", "get_earnings_results", "get_equity_price_book", "get_equity_orders",
         "get_advanced_orders", "get_indexes", "get_equity_positions", "review_equity_order"}
WRITES = {"place_equity_order", "cancel_equity_order", "place_advanced_order", "cancel_advanced_order"}
ALLOWED = READS | WRITES
DONE = {"filled", "cancelled", "rejected", "failed", "voided", "partially_filled_rest_cancelled"}


class RobinhoodError(Exception):
    """Robinhood answered and said no."""


class NotConnected(RobinhoodError):
    pass


class Unreachable(Exception):
    """No clear answer, so an order may or may not have gone through."""


def _pinned(url: str) -> str:
    p = urlsplit(url)
    host = p.hostname or ""
    if p.scheme != "https" or p.username or p.port not in (None, 443) or \
            not (host == "robinhood.com" or host.endswith(".robinhood.com")):
        raise RobinhoodError("Robinhood sign-in pointed at an unexpected address, so it was stopped")
    return url


class Client:
    def __init__(self, db: DB, redirect_uri: str, transport: httpx.AsyncBaseTransport | None = None):
        self.db, self.redirect_uri = db, redirect_uri
        self.http = httpx.AsyncClient(timeout=30, transport=transport)
        self.ids = itertools.count(1)
        self.session: str | None = None
        self.ready = False
        self.auth_lock = asyncio.Lock()
        self.pending: dict | None = None  # one sign-in attempt at a time

    # --- sign-in (OAuth 2.1 with PKCE; the password is only ever typed on robinhood.com) ---

    @property
    def connected(self) -> bool:
        return bool(self.db.get("robinhood_token"))

    async def _discover(self) -> dict:
        try:
            resource = (await self.http.get(METADATA[0])).raise_for_status().json()
            server = (await self.http.get(METADATA[1])).raise_for_status().json()
        except (httpx.HTTPError, ValueError) as e:
            raise RobinhoodError("Couldn't reach Robinhood's sign-in service. Try again in a minute.") from e
        if resource.get("resource") != MCP_URL or "S256" not in server.get("code_challenge_methods_supported", []):
            raise RobinhoodError("Robinhood changed its sign-in, so this app needs an update")
        for key in ("authorization_endpoint", "token_endpoint", "registration_endpoint"):
            _pinned(server[key])
        return server

    async def start_login(self) -> str:
        server = await self._discover()
        reg = await self.http.post(server["registration_endpoint"], json={
            "client_name": "Running With the Bulls (self-hosted)", "redirect_uris": [self.redirect_uri],
            "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": "internal"})
        if reg.status_code >= 400:
            raise RobinhoodError(f"Robinhood wouldn't register this app (error {reg.status_code})")
        verifier = secrets.token_urlsafe(64)
        self.pending = {"client_id": reg.json()["client_id"], "verifier": verifier, "at": time.time(),
                        "state": secrets.token_urlsafe(32), "token_endpoint": server["token_endpoint"]}
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        return server["authorization_endpoint"] + "?" + urlencode({
            "response_type": "code", "client_id": self.pending["client_id"], "redirect_uri": self.redirect_uri,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": self.pending["state"],
            "scope": "internal", "resource": MCP_URL})

    async def finish_login(self, code: str, state: str) -> None:
        p = self.pending
        if not p or time.time() - p["at"] > 900 or not secrets.compare_digest(p["state"].encode(), state.encode()):
            raise RobinhoodError("That sign-in link expired. Press Connect Robinhood again.")
        self.pending = None
        await self._token(p["token_endpoint"], p["client_id"], {
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "code_verifier": p["verifier"]})
        self.ready = False

    async def _token(self, endpoint: str, client_id: str, form: dict, old_refresh: str | None = None) -> None:
        try:
            r = await self.http.post(_pinned(endpoint), data=form | {"client_id": client_id, "resource": MCP_URL})
        except httpx.HTTPError as e:
            raise Unreachable("Couldn't reach Robinhood to sign in") from e
        if r.status_code >= 500 or r.status_code == 429:
            raise Unreachable("Robinhood's sign-in service is busy")
        if r.status_code >= 400:
            if old_refresh:
                self.disconnect()
            raise NotConnected("Robinhood sign-in ended. Connect again.")
        body = r.json()
        self.db.set("robinhood_token", {
            "access": body["access_token"], "refresh": body.get("refresh_token") or old_refresh,
            "expires": time.time() + float(body.get("expires_in", 3600)), "client_id": client_id,
            "endpoint": endpoint})

    def disconnect(self) -> None:
        self.db.set("robinhood_token", None)
        self.ready, self.session = False, None

    async def _access(self, rejected: str | None = None) -> str:
        async with self.auth_lock:
            tok = self.db.get("robinhood_token")
            if not tok:
                raise NotConnected("Robinhood isn't connected")
            if tok["access"] == rejected or tok["expires"] < time.time() + 60:
                if not tok["refresh"]:
                    self.disconnect()
                    raise NotConnected("Robinhood sign-in ended. Connect again.")
                await self._token(tok["endpoint"], tok["client_id"], {
                    "grant_type": "refresh_token", "refresh_token": tok["refresh"], "scope": "internal"},
                    tok["refresh"])
                tok = self.db.get("robinhood_token")
            return tok["access"]

    # --- MCP over HTTP ---

    async def _post(self, body: dict) -> dict | None:
        access = await self._access()
        for attempt in (1, 2):
            headers = {"Authorization": f"Bearer {access}", "Accept": "application/json, text/event-stream",
                       "MCP-Protocol-Version": PROTOCOL}
            if self.session:
                headers["Mcp-Session-Id"] = self.session
            try:
                r = await self.http.post(MCP_URL, json=body, headers=headers)
            except httpx.HTTPError as e:
                raise Unreachable("Couldn't reach Robinhood") from e
            if r.status_code == 401 and attempt == 1:
                access = await self._access(rejected=access)
                continue
            break
        if r.status_code == 401:
            raise NotConnected("Robinhood refused the sign-in. Connect again.")
        if r.status_code in (400, 404) and self.session:  # the MCP session ended before the call ran
            self.ready, self.session = False, None
            raise SessionEnded()
        if r.status_code == 429 or r.status_code >= 500:
            raise Unreachable(f"Robinhood is busy (error {r.status_code})")
        if r.status_code >= 400:
            raise RobinhoodError(f"Robinhood refused the request (error {r.status_code})")
        self.session = r.headers.get("mcp-session-id", self.session)
        if "id" not in body:
            return None
        try:
            if "text/event-stream" in r.headers.get("content-type", ""):
                for chunk in r.text.replace("\r\n", "\n").split("\n\n"):
                    data = "\n".join(x[5:].lstrip() for x in chunk.split("\n") if x.startswith("data:"))
                    if data and (msg := json.loads(data)).get("id") == body["id"]:
                        return msg
                raise ValueError("no matching reply")
            return r.json()
        except ValueError as e:
            raise Unreachable("Robinhood's answer couldn't be read") from e

    async def _handshake(self) -> None:
        if self.ready:
            return
        self.session = None
        msg = await self._post({"jsonrpc": "2.0", "id": next(self.ids), "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "running-with-the-bulls", "version": "1.0"}}})
        if not msg or "error" in msg:
            raise RobinhoodError("Robinhood wouldn't start a session")
        await self._post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        self.ready = True

    async def call(self, tool: str, **args) -> dict:
        if tool not in ALLOWED:
            raise RobinhoodError(f"This app may not use {tool}")
        for attempt in (1, 2):
            try:
                await self._handshake()
                msg = await self._post({"jsonrpc": "2.0", "id": next(self.ids), "method": "tools/call",
                                        "params": {"name": tool, "arguments": args}})
                break
            except SessionEnded:
                if attempt == 2:
                    raise Unreachable("Robinhood keeps ending the session") from None
        if "error" in msg:
            raise RobinhoodError(str(msg["error"].get("message", "Unknown error"))[:300])
        result = msg.get("result", {})
        text = " ".join(c.get("text", "") for c in result.get("content", []) if c.get("type") == "text")
        if result.get("isError"):
            raise RobinhoodError(text[:300] or "Robinhood refused the request")
        body = result.get("structuredContent")
        if body is None:
            try:
                body = json.loads(text)
            except ValueError as e:
                raise Unreachable("Robinhood's answer couldn't be read") from e
        return body.get("data", body)


class SessionEnded(Exception):
    pass


def _num(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def _when(s: str) -> datetime:
    t = datetime.fromisoformat(s.replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _chunks(items: list[str], n: int):
    return (items[i:i + n] for i in range(0, len(items), n))


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Market:
    """Real quotes and history. Used by both practice and live trading."""

    def __init__(self, client: Client):
        self.client = client

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    async def quotes(self, symbols: list[str]) -> dict[str, Quote]:
        out = {}
        for group in _chunks(symbols, 20):
            for row in (await self.client.call("get_equity_quotes", symbols=group)).get("results") or []:
                q = (row or {}).get("quote") or {}
                try:
                    if q["state"] != "active" or not q["has_traded"]:
                        continue
                    seen = max(_when(q[k]) for k in ("venue_bid_time", "venue_ask_time", "venue_last_trade_time")
                               if q.get(k))
                    out[q["symbol"]] = Quote(symbol=q["symbol"], bid=_num(q["bid_price"]), ask=_num(q["ask_price"]),
                                             last=_num(q["last_trade_price"]), t=seen)
                except (KeyError, ValueError):
                    continue
        return out

    async def bars(self, symbols: list[str], start: datetime, interval: str) -> dict[str, list[Bar]]:
        out: dict[str, list[Bar]] = {}
        for group in _chunks(symbols, 10):
            try:
                out |= await self._bars(group, start, interval)
            except RobinhoodError:
                if len(group) == 1:
                    continue
                for s in group:  # one bad ticker or an oversized request shouldn't lose the whole group
                    try:
                        out |= await self._bars([s], start, interval)
                    except RobinhoodError as e:
                        log.warning("no %s bars for %s: %s", interval, s, e)
        return out

    async def _bars(self, symbols, start, interval) -> dict[str, list[Bar]]:
        data = await self.client.call("get_equity_historicals", symbols=symbols, start_time=_iso(start),
                                      interval=interval, bounds="regular", adjustment_type="split")
        return {r["symbol"]: [Bar(t=_when(b["begins_at"]), o=b["open_price"], h=b["high_price"], l=b["low_price"],
                                  c=b["close_price"], v=b["volume"])
                              for b in r["bars"] or [] if b and not b.get("interpolated")]
                for r in data.get("results") or []}

    async def details(self, symbol: str) -> dict:
        """Everything else worth showing the analysts. A missing piece is left out, never guessed."""
        async def safe(tool, **kw):
            try:
                return await self.client.call(tool, **kw)
            except NotConnected:
                raise
            except (RobinhoodError, Unreachable) as e:
                return {"unavailable": str(e)}
        fund, news, earn, book = await asyncio.gather(
            safe("get_equity_fundamentals", symbols=[symbol]), safe("get_equity_news", symbol=symbol, limit=8),
            safe("get_earnings_results", symbol=symbol), safe("get_equity_price_book", symbols=[symbol]))
        f = ((fund.get("results") or [{}])[0]) or {}
        keep = ("sector", "industry", "market_cap", "float", "pe_ratio", "average_volume_30_days", "high_52_weeks",
                "low_52_weeks", "description", "financial_status_description", "open", "high", "low", "volume")
        books = (book.get("books") or [{}])[0] or {}
        return {"fundamentals": {k: f[k] for k in keep if f.get(k)},
                "news": [{"at": a.get("published_at"), "publisher": a.get("publisher"), "title": a.get("title"),
                          "preview": (a.get("preview_text") or "")[:400]} for a in news.get("articles") or []],
                "earnings": (earn.get("results") or [])[-4:], "earnings_known": "unavailable" not in earn,
                "order_book": {"bids": (books.get("bids") or [])[:5], "asks": (books.get("asks") or [])[:5]}}

    async def next_report(self, details: dict, today: date) -> date | None:
        days = [date.fromisoformat(e["report"]["date"]) for e in details["earnings"]
                if (e.get("report") or {}).get("date")]
        return min((d for d in days if d >= today), default=None)

    async def indexes(self) -> list[dict]:
        try:
            rows = (await self.client.call("get_indexes", symbols="SPX,NDX,VIX,RUT")).get("indexes") or []
            return [{"symbol": r["symbol"], "value": r.get("current_value")} for r in rows]
        except (RobinhoodError, Unreachable, KeyError):
            return []


class LiveBroker:
    """Real orders, only ever in the one account Robinhood opened for agents."""

    def __init__(self, client: Client):
        self.client = client
        self.account: str | None = None

    async def agent_account(self) -> dict | None:
        rows = (await self.client.call("get_accounts")).get("accounts") or []
        ok = [a for a in rows if a and a.get("agentic_allowed") is True and a.get("state") == "active"
              and not a.get("deactivated")]
        if len(ok) != 1:
            self.account = None
            return None
        self.account = ok[0]["account_number"]
        return ok[0]

    async def _acct(self) -> str:
        if not self.account and not await self.agent_account():
            raise RobinhoodError("No agentic trading account was found on your Robinhood login")
        return self.account

    async def summary(self) -> dict:
        p = await self.client.call("get_portfolio", account_number=await self._acct())
        bp = p.get("buying_power") or {}
        # Never borrow: use the smaller of the two figures Robinhood gives.
        cash = min(_num(bp.get("unleveraged_buying_power")), _num(bp.get("buying_power")))
        return {"last4": self.account[-4:], "value": _num(p.get("total_value")), "buying_power": max(0.0, cash)}

    async def buying_power(self) -> float:
        return (await self.summary())["buying_power"]

    async def place_entry(self, t: Trade) -> str:
        order = {"account_number": await self._acct(), "symbol": t.symbol, "side": "buy", "type": "limit",
                 "quantity": str(t.qty), "limit_price": f"{t.limit:.2f}", "time_in_force": "gfd",
                 "market_hours": "regular_hours"}
        checks = (await self.client.call("review_equity_order", **order)).get("order_checks")
        if checks:
            raise RobinhoodError(f"Robinhood flagged the order: {checks.get('alert_type', 'see the Robinhood app')}")
        return (await self.client.call("place_equity_order", **order, ref_id=t.id))["order"]["id"]

    async def find_entry(self, t: Trade) -> str | None:
        """After a lost reply: did the buy reach Robinhood?"""
        data = await self.client.call("get_equity_orders", account_number=await self._acct(), symbol=t.symbol,
                                      created_at_gte=_iso(t.created_at - timedelta(seconds=30)))
        for o in data.get("orders") or []:
            if o["side"] == "buy" and _num(o.get("quantity")) == t.qty and _num(o.get("price")) == t.limit:
                return o["id"]
        return None

    @staticmethod
    def _status(o: dict) -> OrderStatus:
        return OrderStatus(done=o["state"] in DONE, filled_qty=_num(o.get("cumulative_quantity")),
                           avg_price=_num(o.get("average_price")), fees=_num(o.get("fees")), state=o["state"])

    async def order_status(self, order_id: str, t: Trade) -> OrderStatus:
        rows = (await self.client.call("get_equity_orders", account_number=await self._acct(),
                                       order_id=order_id)).get("orders") or []
        if not rows:
            raise Unreachable("Robinhood didn't return the order")
        return self._status(rows[0])

    async def cancel(self, order_id: str) -> None:
        await self.client.call("cancel_equity_order", account_number=await self._acct(), order_id=order_id)

    async def protect(self, t: Trade, qty: int, ref: str) -> str:
        """A stop-loss and a take-profit held at Robinhood, so they work even if this app is off."""
        data = await self.client.call(
            "place_advanced_order", account_number=await self._acct(), symbol=t.symbol, side="sell",
            quantity=str(qty), take_profit_limit_price=f"{t.target:.2f}", stop_loss_stop_price=f"{t.stop:.2f}",
            time_in_force="gtc", market_hours="regular_hours", ref_id=ref)
        return data["advanced_order"]["id"]

    async def protect_status(self, order_id: str, t: Trade) -> OrderStatus:
        rows = (await self.client.call("get_advanced_orders", account_number=await self._acct(),
                                       order_id=order_id)).get("advanced_orders") or []
        legs = [x.get("order") for x in (rows[0].get("advanced_order_links") or [])] if rows else []
        if not legs or not all(legs):
            raise Unreachable("Robinhood didn't return the protective order")
        parts = [(self._status(o), "stop" if o.get("trigger") == "stop" else "target") for o in legs]
        qty = sum(p.filled_qty for p, _ in parts)
        value = sum(p.filled_qty * p.avg_price for p, _ in parts)
        main = max(parts, key=lambda x: x[0].filled_qty)[1]
        return OrderStatus(done=all(p.done for p, _ in parts) or rows[0]["state"] in DONE, filled_qty=qty,
                           avg_price=value / qty if qty else 0, fees=sum(p.fees for p, _ in parts),
                           state=rows[0]["state"], leg=main)

    async def cancel_protect(self, order_id: str) -> None:
        await self.client.call("cancel_advanced_order", account_number=await self._acct(), order_id=order_id)

    async def place_exit(self, t: Trade, qty: float, ref: str) -> str:
        data = await self.client.call(
            "place_equity_order", account_number=await self._acct(), symbol=t.symbol, side="sell", type="market",
            quantity=f"{qty:g}", time_in_force="gfd", market_hours="regular_hours", ref_id=ref)
        return data["order"]["id"]

    async def held(self, t: Trade) -> float:
        args = {"account_number": await self._acct()}
        while True:
            data = await self.client.call("get_equity_positions", **args)
            for p in data.get("positions") or []:
                if p and p["symbol"] == t.symbol:
                    return _num(p["quantity"])
            cursor = parse_qs(urlsplit(data.get("next") or "").query).get("cursor")
            if not cursor or cursor[0] == args.get("cursor"):
                return 0.0
            args["cursor"] = cursor[0]
