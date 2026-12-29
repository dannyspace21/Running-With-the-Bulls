"""A stand-in for Robinhood's MCP server, with switches for the ways real life goes wrong."""
import json
from datetime import datetime, timezone

import httpx


class FakeRobinhood:
    def __init__(self):
        self.now = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
        self.price = {}
        self.orders, self.ocos, self.refs, self.held = {}, {}, {}, {}
        self.calls = []
        self.fill = True
        self.fill_qty = None
        self.lose_reply = set()   # the request works but the answer never arrives
        self.refuse = {}          # tool -> message
        self.alert = None
        self.expire_token = False
        self.sse = False

    def transport(self):
        return httpx.MockTransport(self.handle)

    def handle(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path == "/.well-known/oauth-protected-resource":
            return httpx.Response(200, json={"resource": "https://agent.robinhood.com/mcp/trading"})
        if path == "/.well-known/oauth-authorization-server":
            return httpx.Response(200, json={
                "authorization_endpoint": "https://robinhood.com/oauth",
                "token_endpoint": "https://api.robinhood.com/oauth2/token/",
                "registration_endpoint": "https://agent.robinhood.com/oauth/trading/register",
                "code_challenge_methods_supported": ["S256"]})
        if path == "/oauth/trading/register":
            return httpx.Response(201, json={"client_id": "client1"})
        if path == "/oauth2/token/":
            self.expire_token = False
            self.token_form = dict(httpx.QueryParams(req.content.decode()))
            return httpx.Response(200, json={"access_token": "good", "refresh_token": "r2", "expires_in": 3600})
        assert path == "/mcp/trading"
        if self.expire_token:
            return httpx.Response(401)
        body = json.loads(req.content)
        if body["method"] == "initialize":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": {}},
                                  headers={"mcp-session-id": "s1"})
        if "id" not in body:
            return httpx.Response(202)
        tool, args = body["params"]["name"], body["params"]["arguments"]
        self.calls.append((tool, args))
        if tool in self.refuse:
            result = {"isError": True, "content": [{"type": "text", "text": self.refuse[tool]}]}
        else:
            result = {"structuredContent": {"data": getattr(self, tool)(**args), "guide": ""}}
        if tool in self.lose_reply:
            self.lose_reply.discard(tool)
            raise httpx.ReadTimeout("lost")
        msg = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.sse:
            return httpx.Response(200, text=f"event: message\r\ndata: {json.dumps(msg)}\r\n\r\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=msg)

    def named(self, tool):
        return [a for t, a in self.calls if t == tool]

    def get_accounts(self):
        base = {"state": "active", "deactivated": False}
        return {"accounts": [base | {"account_number": "MAIN0001", "agentic_allowed": False},
                             base | {"account_number": "AGENT0002", "agentic_allowed": True}]}

    def get_portfolio(self, account_number):
        return {"total_value": "1000", "buying_power": {"buying_power": "2000", "unleveraged_buying_power": "1000"}}

    def get_equity_quotes(self, symbols):
        t = self.now.isoformat()
        return {"results": [{"quote": {
            "symbol": s, "state": "active", "has_traded": True, "bid_price": f"{self.price[s] - .01:.2f}",
            "ask_price": f"{self.price[s] + .01:.2f}", "last_trade_price": str(self.price[s]), "venue_bid_time": t,
            "venue_ask_time": t, "venue_last_trade_time": t}} for s in symbols if s in self.price]}

    def get_equity_positions(self, account_number, cursor=None):
        return {"positions": [{"symbol": s, "quantity": str(q)} for s, q in self.held.items() if q], "next": ""}

    def review_equity_order(self, **a):
        return {"order_checks": {"alert_type": self.alert} if self.alert else {}}

    def place_equity_order(self, ref_id, account_number, symbol, side, quantity, **a):
        assert account_number == "AGENT0002"
        if ref_id in self.refs:
            return {"order": self.refs[ref_id]}
        qty = float(quantity)
        if side == "sell":
            assert not any(o["symbol"] == symbol and o["state"] == "confirmed" for o in self.ocos.values()), \
                "sold while shares were locked by the stop"
            assert qty <= self.held.get(symbol, 0), "sold more than held"
        o = {"id": f"o{len(self.orders)}", "symbol": symbol, "side": side, "quantity": quantity, "fees": "0",
             "price": a.get("limit_price"), "state": "confirmed", "cumulative_quantity": "0", "average_price": None}
        self.orders[o["id"]] = self.refs[ref_id] = o
        if self.fill:
            self._fill(o, self.fill_qty or qty)
        return {"order": o}

    def _fill(self, o, qty):
        sign = 1 if o["side"] == "buy" else -1
        self.held[o["symbol"]] = self.held.get(o["symbol"], 0) + sign * qty
        o.update(cumulative_quantity=str(qty), average_price=str(self.price[o["symbol"]]),
                 state="filled" if qty == float(o["quantity"]) else "partially_filled")

    def cancel_equity_order(self, account_number, order_id):
        o = self.orders[order_id]
        o["state"] = "partially_filled_rest_cancelled" if float(o["cumulative_quantity"]) else "cancelled"
        return {"accepted": True}

    def get_equity_orders(self, account_number, order_id=None, symbol=None, created_at_gte=None):
        return {"orders": [o for o in self.orders.values()
                           if order_id in (None, o["id"]) and symbol in (None, o["symbol"])]}

    def place_advanced_order(self, ref_id, account_number, symbol, quantity, **a):
        if ref_id not in self.refs:
            def leg(trigger):
                return {"state": "confirmed", "cumulative_quantity": "0", "average_price": None, "fees": "0",
                        "trigger": trigger}
            o = {"id": f"a{len(self.ocos)}", "symbol": symbol, "qty": float(quantity), "state": "confirmed",
                 "advanced_order_links": [{"order": leg("immediate")}, {"order": leg("stop")}]}
            self.ocos[o["id"]] = self.refs[ref_id] = o
        return {"advanced_order": self.refs[ref_id]}

    def hit(self, oco, leg, price, qty=None):
        qty = qty or oco["qty"]
        target, stop = (x["order"] for x in oco["advanced_order_links"])
        won, lost = (stop, target) if leg == "stop" else (target, stop)
        won.update(state="filled", cumulative_quantity=str(qty), average_price=str(price), fees="0.01")
        lost["state"], oco["state"] = "cancelled", "filled"
        self.held[oco["symbol"]] -= qty

    def cancel_advanced_order(self, account_number, order_id):
        o = self.ocos[order_id]
        if o["state"] == "confirmed":
            o["state"] = "cancelled"
            for x in o["advanced_order_links"]:
                x["order"]["state"] = "cancelled"
        return {"request_status": "pending_cancel"}

    def get_advanced_orders(self, account_number, order_id):
        return {"advanced_orders": [self.ocos[order_id]]}

    # --- market data for a whole planned day ---

    def get_equity_historicals(self, symbols, start_time, interval, bounds, adjustment_type):
        assert len(symbols) <= 10
        from datetime import timedelta
        et_open = self.now.replace(hour=14, minute=30, second=0)
        out = []
        for s in symbols:
            p, rows = self.price[s], []
            if interval == "day":  # Robinhood stamps daily bars at midnight UTC
                for i in range(260, -1, -1):
                    rows.append((et_open.replace(hour=0, minute=0) - timedelta(days=i), p - 2, p - 1, p - 3, p - 2, 5e6))
            else:
                first = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
                for d in range(20, -1, -1):
                    for i in range(3):
                        t = et_open - timedelta(days=d) + timedelta(minutes=5 * i)
                        if first <= t <= self.now:
                            lo = p - 1 + 0.4 * i
                            rows.append((t, lo, p - 0.1, lo - .1, lo + 0.5, 3e5 if d == 0 else 1e5))
            out.append({"symbol": s, "bars": [
                {"begins_at": t.isoformat().replace("+00:00", "Z"), "open_price": str(o), "high_price": str(h),
                 "low_price": str(lo), "close_price": str(c), "volume": int(v)} for t, o, h, lo, c, v in rows]})
        return {"results": out}

    def get_equity_fundamentals(self, symbols):
        return {"results": [{"symbol": symbols[0], "sector": "Tech", "market_cap": "1"}]}

    def get_equity_news(self, symbol, limit):
        return {"articles": [{"title": "Big contract", "publisher": "Wire", "published_at": "2026-12-28"}]}

    def get_earnings_results(self, symbol):
        return {"results": [{"symbol": symbol, "report": {"date": getattr(self, "report", "2027-01-28")}}]}

    def get_equity_price_book(self, symbols):
        return {"books": [{"bids": [{"price": "1", "quantity": "2"}], "asks": []}]}

    def get_indexes(self, symbols):
        return {"indexes": [{"symbol": "VIX", "current_value": "15"}]}
