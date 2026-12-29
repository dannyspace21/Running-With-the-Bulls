"""SQLite storage on the Docker volume."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

from .models import Settings, Trade


class DB:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "app.db"
        self.con = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        os.chmod(path, 0o600)  # holds the Robinhood sign-in token
        self.con.executescript("""
            PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;
            CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trades(id TEXT PRIMARY KEY, mode TEXT, state TEXT, created TEXT, data TEXT);
            CREATE INDEX IF NOT EXISTS trades_mode ON trades(mode, state);
            CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, at TEXT, mode TEXT, kind TEXT, message TEXT);
        """)

    def get(self, key: str, default=None):
        row = self.con.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key: str, value) -> None:
        self.con.execute("INSERT INTO kv VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value)))

    def settings(self) -> Settings:
        return Settings(**self.get("settings", {}))

    def save(self, t: Trade) -> None:
        self.con.execute("INSERT INTO trades VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                         "state=excluded.state, data=excluded.data",
                         (t.id, t.mode, t.state, t.created_at.isoformat(), t.model_dump_json()))

    def trades(self, mode: str, limit: int = 2000) -> list[Trade]:
        """Newest first. Active trades are always included, however old."""
        rows = self.con.execute(
            "SELECT data FROM trades WHERE mode=? AND (state NOT IN ('closed','failed') OR id IN "
            "(SELECT id FROM trades WHERE mode=? ORDER BY created DESC LIMIT ?)) ORDER BY created DESC",
            (mode, mode, limit))
        return [Trade.model_validate_json(r[0]) for r in rows]

    def event(self, now: datetime, mode: str, kind: str, message: str) -> None:
        self.con.execute("INSERT INTO events(at,mode,kind,message) VALUES(?,?,?,?)",
                         (now.isoformat(), mode, kind, message[:1000]))

    def events(self, mode: str, limit: int = 100) -> list[dict]:
        rows = self.con.execute("SELECT at,kind,message FROM events WHERE mode=? ORDER BY id DESC LIMIT ?",
                                (mode, limit))
        return [dict(zip(("at", "kind", "message"), r)) for r in rows]

    def clear_demo(self) -> None:
        self.con.execute("DELETE FROM trades WHERE mode='demo'")
        self.con.execute("DELETE FROM events WHERE mode='demo'")
