"""The bridge's own small state: Tofa's webhooks, 32-bit numbers for things nexcrate names otherwise, the event cursor."""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS ids (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, key TEXT NOT NULL,
  UNIQUE (kind, key));
CREATE TABLE IF NOT EXISTS webhooks (id INTEGER PRIMARY KEY AUTOINCREMENT, conn TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS selected (kind TEXT NOT NULL, tmdb INTEGER NOT NULL, version TEXT NOT NULL,
  PRIMARY KEY (kind, tmdb));
CREATE TABLE IF NOT EXISTS tvdb (tmdb INTEGER PRIMARY KEY, tvdb INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: str | Path) -> None:
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        self._db.close()

    def _all(self, sql: str, *args: Any) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _one(self, sql: str, *args: Any) -> tuple | None:
        rows = self._all(sql, *args)
        return rows[0] if rows else None

    # Numbers
    def number(self, kind: str, key: str) -> int:
        row = self._one("SELECT id FROM ids WHERE kind = ? AND key = ?", kind, key)
        if row is None:
            self._all("INSERT OR IGNORE INTO ids (kind, key) VALUES (?, ?)", kind, key)
            row = self._one("SELECT id FROM ids WHERE kind = ? AND key = ?", kind, key)
        assert row is not None
        return row[0]

    def key(self, kind: str, number: int) -> str | None:
        row = self._one("SELECT key FROM ids WHERE kind = ? AND id = ?", kind, number)
        return row[0] if row else None

    def keys(self, kind: str) -> list[tuple[int, str]]:
        return self._all("SELECT id, key FROM ids WHERE kind = ? ORDER BY id", kind)

    # The version a title was last asked for
    def select(self, kind: str, tmdb: int, version: str) -> None:
        self._all("INSERT OR REPLACE INTO selected VALUES (?, ?, ?)", kind, tmdb, version)

    def selected(self, kind: str) -> dict[int, str]:
        return dict(self._all("SELECT tmdb, version FROM selected WHERE kind = ?", kind))

    # TMDB to TVDB, kept so that a series already gone can still be named
    def remember_tvdb(self, tmdb: int, tvdb: int) -> None:
        if self.tvdb(tmdb) != tvdb:
            self._all("INSERT OR REPLACE INTO tvdb VALUES (?, ?)", tmdb, tvdb)

    def tvdb(self, tmdb: int) -> int | None:
        row = self._one("SELECT tvdb FROM tvdb WHERE tmdb = ?", tmdb)
        return row[0] if row else None

    # Webhooks
    def webhooks(self, conn: str | None = None) -> list[tuple[int, str, dict[str, Any]]]:
        rows = (
            self._all("SELECT id, conn, body FROM webhooks ORDER BY id")
            if conn is None
            else self._all("SELECT id, conn, body FROM webhooks WHERE conn = ? ORDER BY id", conn)
        )
        return [(i, c, {**json.loads(b), "id": i}) for i, c, b in rows]

    def add_webhook(self, conn: str, body: dict[str, Any]) -> int:
        with self._lock:
            cursor = self._db.execute("INSERT INTO webhooks (conn, body) VALUES (?, ?)", (conn, json.dumps(body)))
            return int(cursor.lastrowid or 0)

    def set_webhook(self, conn: str, number: int, body: dict[str, Any]) -> None:
        self._all("UPDATE webhooks SET body = ? WHERE id = ? AND conn = ?", json.dumps(body), number, conn)

    def drop_webhook(self, conn: str, number: int) -> bool:
        with self._lock:
            return self._db.execute("DELETE FROM webhooks WHERE id = ? AND conn = ?", (number, conn)).rowcount > 0

    # Meta
    def get(self, name: str) -> str | None:
        row = self._one("SELECT value FROM meta WHERE name = ?", name)
        return row[0] if row else None

    def set(self, name: str, value: str) -> None:
        self._all("INSERT OR REPLACE INTO meta VALUES (?, ?)", name, value)
