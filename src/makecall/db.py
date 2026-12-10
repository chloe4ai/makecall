"""SQLite storage for API keys and calls.

One file, stdlib sqlite3, a lock around every statement. Call volume for a
personal or small-team deployment is a few hundred rows a day at most.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import threading
import time
import uuid
from typing import Any

KEY_PREFIX = "mc_"

TERMINAL_STATUSES = {"completed", "busy", "no-answer", "failed", "canceled"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_keys (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    key_hash TEXT NOT NULL UNIQUE,
    created_at REAL NOT NULL,
    revoked_at REAL
);
CREATE TABLE IF NOT EXISTS calls (
    id TEXT PRIMARY KEY,
    key_id TEXT NOT NULL,
    relay_token TEXT NOT NULL,
    to_number TEXT NOT NULL,
    from_number TEXT NOT NULL,
    task TEXT NOT NULL,
    context TEXT,
    language TEXT NOT NULL,
    on_behalf_of TEXT,
    callback_url TEXT,
    max_minutes INTEGER NOT NULL,
    status TEXT NOT NULL,
    twilio_sid TEXT,
    error TEXT,
    end_reason TEXT,
    transcript TEXT NOT NULL DEFAULT '[]',
    outcome TEXT,
    created_at REAL NOT NULL,
    answered_at REAL,
    ended_at REAL,
    finalized_at REAL
);
CREATE INDEX IF NOT EXISTS calls_by_key ON calls (key_id, created_at);
"""

_CALL_JSON_FIELDS = ("transcript", "outcome")


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


class DB:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    # --- API keys ---------------------------------------------------------

    def create_key(self, name: str) -> tuple[str, str]:
        """Returns (key_id, raw_key). The raw key is shown once and never stored."""
        raw = KEY_PREFIX + secrets.token_urlsafe(32)
        key_id = "key_" + uuid.uuid4().hex[:12]
        self._exec(
            "INSERT INTO api_keys (id, name, key_hash, created_at) VALUES (?, ?, ?, ?)",
            (key_id, name, hash_key(raw), time.time()),
        )
        return key_id, raw

    def key_id_for(self, raw: str) -> str | None:
        if not raw.startswith(KEY_PREFIX):
            return None
        row = self._exec(
            "SELECT id FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL", (hash_key(raw),)
        ).fetchone()
        return row["id"] if row else None

    def list_keys(self) -> list[dict[str, Any]]:
        rows = self._exec("SELECT id, name, created_at, revoked_at FROM api_keys ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def revoke_key(self, key_id: str) -> bool:
        cur = self._exec(
            "UPDATE api_keys SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL", (time.time(), key_id)
        )
        return cur.rowcount == 1

    # --- calls ------------------------------------------------------------

    def create_call(
        self,
        *,
        key_id: str,
        to_number: str,
        from_number: str,
        task: str,
        context: str | None,
        language: str,
        on_behalf_of: str | None,
        callback_url: str | None,
        max_minutes: int,
    ) -> dict[str, Any]:
        call_id = "call_" + uuid.uuid4().hex[:16]
        self._exec(
            """INSERT INTO calls (id, key_id, relay_token, to_number, from_number, task, context,
                   language, on_behalf_of, callback_url, max_minutes, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?)""",
            (
                call_id, key_id, secrets.token_urlsafe(24), to_number, from_number, task, context,
                language, on_behalf_of, callback_url, max_minutes, time.time(),
            ),
        )
        return self.get_call(call_id)  # type: ignore[return-value]

    def get_call(self, call_id: str) -> dict[str, Any] | None:
        row = self._exec("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        return _decode(row) if row else None

    def list_calls(self, key_id: str, limit: int = 20) -> list[dict[str, Any]]:
        rows = self._exec(
            "SELECT * FROM calls WHERE key_id = ? ORDER BY created_at DESC LIMIT ?", (key_id, limit)
        ).fetchall()
        return [_decode(r) for r in rows]

    def calls_since(self, key_id: str, since: float) -> int:
        row = self._exec(
            "SELECT COUNT(*) AS n FROM calls WHERE key_id = ? AND created_at >= ? AND status != 'rejected'",
            (key_id, since),
        ).fetchone()
        return int(row["n"])

    def update_call(self, call_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols, vals = [], []
        for k, v in fields.items():
            if k in _CALL_JSON_FIELDS and v is not None:
                v = json.dumps(v, ensure_ascii=False)
            cols.append(f"{k} = ?")
            vals.append(v)
        self._exec(f"UPDATE calls SET {', '.join(cols)} WHERE id = ?", (*vals, call_id))

    def claim_finalize(self, call_id: str) -> bool:
        """Atomically mark a call as being finalized. True for exactly one caller."""
        cur = self._exec(
            "UPDATE calls SET finalized_at = ? WHERE id = ? AND finalized_at IS NULL", (time.time(), call_id)
        )
        return cur.rowcount == 1


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    for k in _CALL_JSON_FIELDS:
        if d.get(k) is not None:
            d[k] = json.loads(d[k])
    return d
