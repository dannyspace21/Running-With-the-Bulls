"""The dashboard and its API."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ValidationError

from . import agents, risk
from .clock import ET, is_open, session
from .db import DB
from .engine import EXIT_WORDS, Engine
from .models import Settings
from .robinhood import Client, RobinhoodError, Unreachable

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
PORT = os.environ.get("APP_PORT", "8000")
SESSION_DAYS = 30
OPEN_PATHS = {"/", "/healthz", "/oauth/callback", "/api/session", "/api/login"}


class Password(BaseModel):
    password: str


class ModeChange(BaseModel):
    mode: str
    confirm: str = ""


class Switch(BaseModel):
    on: bool


class Pasted(BaseModel):
    url: str


def make_app(folder: Path, engine_factory=None) -> FastAPI:
    db = DB(folder)
    client = Client(db, f"http://127.0.0.1:{PORT}/oauth/callback")
    engine: Engine = engine_factory(db, client) if engine_factory else Engine(db, client)
    claude = {"ok": False, "method": None, "ends": None, "checked": 0.0}
    failures: list[float] = []

    async def check_connections(force: bool = False) -> None:
        if not force and time.time() - claude["checked"] < 600:
            return
        claude.update(await agents.signed_in(), checked=time.time())
        engine.account = None
        if client.connected:
            try:
                if await engine.live_broker.agent_account():
                    engine.account = await engine.live_broker.summary()
            except (RobinhoodError, Unreachable) as e:
                engine._problem(str(e))

    async def keep_checking():
        while True:
            try:
                await check_connections()
            except Exception:
                logging.exception("connection check failed")
            await asyncio.sleep(60)

    @asynccontextmanager
    async def life(_):
        tasks = [asyncio.create_task(engine.run()), asyncio.create_task(keep_checking())]
        yield
        for t in tasks:
            t.cancel()

    app = FastAPI(lifespan=life, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.engine, app.state.claude = engine, claude

    def hash_pw(pw: str, salt: bytes) -> str:
        return hashlib.scrypt(pw.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26).hex()

    def signed_in(request: Request) -> bool:
        token = hashlib.sha256(request.cookies.get("session", "").encode()).hexdigest()
        return db.get("sessions", {}).get(token, 0) > time.time()

    @app.middleware("http")
    async def guard(request: Request, call_next):
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "Request came from another site"}, 403)
        if request.url.path not in OPEN_PATHS and not signed_in(request):
            return JSONResponse({"detail": "Sign in first"}, 401)
        r = await call_next(request)
        r.headers.update({"Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
                          "X-Content-Type-Options": "nosniff", "Content-Security-Policy":
                          "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'"})
        return r

    @app.get("/")
    async def home():
        return FileResponse(Path(__file__).parent / "static" / "index.html")

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/api/session")
    async def get_session(request: Request):
        return {"has_password": bool(db.get("password")), "signed_in": signed_in(request)}

    @app.post("/api/login")
    async def login(body: Password):
        """The first password ever sent becomes the password."""
        failures[:] = [f for f in failures if f > time.time() - 300]
        if len(failures) >= 8:
            raise HTTPException(429, "Too many tries. Wait five minutes.")
        saved = db.get("password")
        if not saved:
            if len(body.password) < 10:
                raise HTTPException(400, "Use at least 10 characters")
            salt = secrets.token_bytes(16)
            db.set("password", {"salt": salt.hex(), "hash": hash_pw(body.password, salt)})
        elif not hmac.compare_digest(saved["hash"], hash_pw(body.password[:200], bytes.fromhex(saved["salt"]))):
            failures.append(time.time())
            raise HTTPException(403, "That password isn't right")
        token = secrets.token_urlsafe(32)
        alive = {k: v for k, v in db.get("sessions", {}).items() if v > time.time()}
        db.set("sessions", alive | {hashlib.sha256(token.encode()).hexdigest(): time.time() + SESSION_DAYS * 86400})
        r = JSONResponse({"ok": True})
        r.set_cookie("session", token, max_age=SESSION_DAYS * 86400, httponly=True, samesite="strict")
        return r

    def live_blockers() -> list[str]:
        s, days = db.settings(), len(db.get("paper_days", []))
        out = []
        if not claude["ok"]:
            out.append("Connect Claude")
        if not client.connected:
            out.append("Connect Robinhood")
        elif not engine.account:
            out.append("Open your Robinhood agentic account")
        elif engine.account["buying_power"] <= 0:
            out.append("Add money to your Robinhood agentic account")
        if days < s.paper_days_before_live:
            out.append(f"Finish practice: {days} of {s.paper_days_before_live} trading days done")
        return out

    @app.get("/api/status")
    async def status():
        s, now = db.settings(), engine.now()
        book = engine.book(now)
        done = [t for t in book.trades if t.state == "closed"]
        wins = [t for t in done if t.pnl > 0]
        hours = session(now)

        def row(t):
            return {"symbol": t.symbol, "qty": t.qty, "strategy": t.strategy, "state": t.state,
                    "entry": t.entry_price, "mark": t.mark, "stop": t.stop, "target": t.target,
                    "pnl": round(t.pnl, 2), "reason": t.reason, "closed_at": t.closed_at,
                    "exit": EXIT_WORDS.get(t.exit_reason, ""), "protected": bool(t.protect_order)}
        return {
            "mode": engine.mode, "running": engine.running, "error": engine.error or engine.desk_error, "now": now.isoformat(),
            "market_open": is_open(now), "opens": hours[0].isoformat() if hours else None,
            "halted": book.halted, "working_on": engine.job_name if engine.job else "",
            "blocked": risk.entries_blocked(s, book, now), "day_pnl": round(book.day_pnl, 2),
            "week_pnl": round(book.week_pnl, 2), "in_use": round(book.in_use, 2),
            "trades_today": len(book.today), "ai_calls": db.get(f"ai:{_today()}", 0),
            "positions": [row(t) for t in book.active], "history": [row(t) for t in done[:50]],
            "record": {"trades": len(done), "wins": len(wins), "total": round(sum(t.pnl for t in done), 2),
                       "avg_win": round(sum(t.pnl for t in wins) / len(wins), 2) if wins else 0,
                       "avg_loss": round(sum(t.pnl for t in done if t.pnl <= 0) / max(1, len(done) - len(wins)), 2)},
            "events": db.events(engine.mode, 60), "research": engine.research(now),
            "lessons": db.get(f"lessons:{engine.mode}") or [], "settings": s.model_dump(),
            "claude": {k: claude[k] for k in ("ok", "method", "ends")},
            "robinhood": {"connected": client.connected, "account": engine.account},
            "paper_days": len(db.get("paper_days", [])), "live_blockers": live_blockers()}

    @app.post("/api/settings")
    async def save_settings(body: dict):
        try:
            s = Settings(**body)
        except ValidationError as e:
            err = e.errors()[0]
            field = str(err["loc"][0]).replace("_", " ") if err["loc"] else ""
            raise HTTPException(400, f"{field}: {err['msg']}".removeprefix(": ").replace("Value error, ", "")) from e
        async with engine.lock:
            if s.watchlist != db.settings().watchlist:
                engine.cache_day = ""
            db.set("settings", s.model_dump())
        return {"ok": True}

    @app.post("/api/mode")
    async def set_mode(body: ModeChange):
        if body.mode not in ("demo", "paper", "live"):
            raise HTTPException(400, "Unknown mode")
        if body.mode == "paper" and not (client.connected and claude["ok"]):
            raise HTTPException(400, "Connect Robinhood and Claude first")
        if body.mode == "live":
            await check_connections(force=True)
            if missing := live_blockers():
                raise HTTPException(400, "Not ready for real money yet. " + "; ".join(missing))
            if body.confirm != "TRADE REAL MONEY":
                raise HTTPException(400, "Type TRADE REAL MONEY to confirm")
        try:
            await engine.set_mode(body.mode)
        except ValueError as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    @app.post("/api/run")
    async def run(body: Switch):
        await engine.set_running(body.on)
        return {"ok": True}

    @app.post("/api/sell-everything")
    async def sell_everything():
        await engine.sell_everything()
        return {"ok": True}

    @app.post("/api/check")
    async def check():
        await check_connections(force=True)
        return {"ok": True}

    @app.post("/api/robinhood/connect")
    async def connect():
        try:
            return {"url": await client.start_login()}
        except (RobinhoodError, Unreachable) as e:
            raise HTTPException(502, str(e)) from e

    @app.post("/api/robinhood/disconnect")
    async def disconnect():
        if engine.mode == "live" and any(t.active for t in db.trades("live")):
            raise HTTPException(400, "Sell everything first")
        client.disconnect()
        engine.account = engine.live_broker.account = None
        return {"ok": True}

    async def finish(query: str) -> None:
        q = {k: v[0] for k, v in parse_qs(query).items()}
        if "code" not in q or "state" not in q:
            raise RobinhoodError("Robinhood didn't finish the sign-in. Press Connect Robinhood again.")
        await client.finish_login(q["code"], q["state"])
        engine.live_broker.account = None
        await check_connections(force=True)

    @app.get("/oauth/callback")
    async def callback(request: Request):
        try:
            await finish(request.url.query)
            title, text = "Robinhood is connected", "Close this tab and go back to the app."
        except (RobinhoodError, Unreachable):
            title, text = "That didn't work", "Close this tab, go back to the app and press Connect Robinhood again."
        return HTMLResponse(f"<!doctype html><meta name=viewport content='width=device-width'><title>{title}</title>"
                            f"<body style='font:18px system-ui;max-width:28rem;margin:20vh auto;padding:1rem'>"
                            f"<h1>{title}</h1><p>{text}</p>")

    @app.post("/api/robinhood/paste")
    async def paste(body: Pasted):
        try:
            await finish(urlsplit(body.url.strip()).query)
        except (RobinhoodError, Unreachable, ValueError) as e:
            raise HTTPException(400, str(e)) from e
        return {"ok": True}

    return app


def _today():
    return datetime.now(ET).date()


def create() -> FastAPI:
    return make_app(Path(os.environ.get("DATA_DIR", "/data")))
