"""SQLite persistence for virtual keys, request logs, usage aggregates and cache entries.

One connection guarded by a lock: every write that must be atomic (log insert +
usage increment) happens inside a single transaction, so concurrent requests
can never lose an update. WAL mode keeps reads cheap.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional

from .config import Tenant

# Statuses where a response was actually served to the caller (and therefore metered).
SERVED_STATUSES = ("ok", "cache_hit", "stream_error", "client_disconnected")

SCHEMA = """
CREATE TABLE IF NOT EXISTS virtual_keys (
    virtual_key        TEXT PRIMARY KEY,
    team               TEXT NOT NULL,
    monthly_budget_usd TEXT NOT NULL,
    requests_per_minute INTEGER NOT NULL,
    tokens_per_minute  INTEGER,
    model_allowlist    TEXT NOT NULL,
    cache_enabled      INTEGER NOT NULL,
    cache_threshold    REAL NOT NULL,
    status             TEXT NOT NULL DEFAULT 'active',
    created_at         TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS request_logs (
    request_id        TEXT PRIMARY KEY,
    virtual_key       TEXT,
    key_hint          TEXT,
    team              TEXT,
    requested_model   TEXT,
    resolved_provider TEXT,
    resolved_model    TEXT,
    status            TEXT NOT NULL,
    http_status       INTEGER NOT NULL,
    error_type        TEXT,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_pico         INTEGER NOT NULL DEFAULT 0,
    cache             TEXT NOT NULL,
    fallback          INTEGER NOT NULL DEFAULT 0,
    route_reason      TEXT,
    retries           INTEGER NOT NULL DEFAULT 0,
    attempts          TEXT,
    stream            INTEGER NOT NULL DEFAULT 0,
    billable          INTEGER NOT NULL DEFAULT 0,
    latency_ms        INTEGER NOT NULL,
    upstream_ms       INTEGER,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_logs_key_time ON request_logs (virtual_key, created_at);
CREATE INDEX IF NOT EXISTS idx_logs_time ON request_logs (created_at);
CREATE TABLE IF NOT EXISTS usage_monthly (
    virtual_key       TEXT NOT NULL,
    month             TEXT NOT NULL,
    requests          INTEGER NOT NULL DEFAULT 0,
    prompt_tokens     INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    cost_pico         INTEGER NOT NULL DEFAULT 0,
    cache_hits        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (virtual_key, month)
);
CREATE TABLE IF NOT EXISTS cache_entries (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    virtual_key  TEXT NOT NULL,
    model        TEXT NOT NULL,
    context_hash TEXT NOT NULL,
    vector       TEXT NOT NULL,
    response     TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL,
    hit_count    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_cache_scope ON cache_entries (virtual_key, model, context_hash);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    """Fixed-width UTC timestamp so string comparison == time comparison."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def month_of(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m")


class Store:
    def __init__(self, path: str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # ---- virtual keys -------------------------------------------------
    def seed_tenants(self, tenants: Iterable[Tenant]) -> None:
        """Upserts seed config; keeps status and created_at of existing keys."""
        now = iso(utc_now())
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for t in tenants:
                    self._db.execute(
                        """INSERT INTO virtual_keys (virtual_key, team, monthly_budget_usd, requests_per_minute,
                               tokens_per_minute, model_allowlist, cache_enabled, cache_threshold, status, created_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(virtual_key) DO UPDATE SET
                               team=excluded.team, monthly_budget_usd=excluded.monthly_budget_usd,
                               requests_per_minute=excluded.requests_per_minute,
                               tokens_per_minute=excluded.tokens_per_minute,
                               model_allowlist=excluded.model_allowlist,
                               cache_enabled=excluded.cache_enabled, cache_threshold=excluded.cache_threshold""",
                        (t.virtual_key, t.team, str(t.monthly_budget_usd), t.requests_per_minute,
                         t.tokens_per_minute, json.dumps(list(t.model_allowlist)), int(t.cache_enabled),
                         t.cache_threshold, t.status, now))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def load_tenants(self) -> Dict[str, Tenant]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM virtual_keys").fetchall()
        return {
            r["virtual_key"]: Tenant(
                virtual_key=r["virtual_key"], team=r["team"],
                monthly_budget_usd=Decimal(r["monthly_budget_usd"]),
                requests_per_minute=r["requests_per_minute"], tokens_per_minute=r["tokens_per_minute"],
                model_allowlist=tuple(json.loads(r["model_allowlist"])),
                cache_enabled=bool(r["cache_enabled"]), cache_threshold=r["cache_threshold"],
                status=r["status"], created_at=r["created_at"])
            for r in rows
        }

    # ---- request log + usage (atomic) ------------------------------------
    def record_request(self, entry: Dict[str, Any]) -> None:
        """Inserts the log entry and, for served requests, increments the monthly usage row
        in the same transaction."""
        cols = ("request_id", "virtual_key", "key_hint", "team", "requested_model", "resolved_provider",
                "resolved_model",
                "status", "http_status", "error_type", "prompt_tokens", "completion_tokens", "cost_pico", "cache",
                "fallback", "route_reason", "retries", "attempts", "stream", "billable", "latency_ms",
                "upstream_ms", "created_at")
        values = []
        defaults = {"prompt_tokens": 0, "completion_tokens": 0, "cost_pico": 0, "fallback": False, "retries": 0,
                    "stream": False, "billable": False, "cache": "bypass"}
        for c in cols:
            v = entry.get(c, defaults.get(c))
            if c == "attempts" and v is not None and not isinstance(v, str):
                v = json.dumps(v)
            if isinstance(v, bool):
                v = int(v)
            values.append(v)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    f"INSERT INTO request_logs ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", values)
                if entry.get("billable"):
                    self._db.execute(
                        """INSERT INTO usage_monthly (virtual_key, month, requests, prompt_tokens,
                               completion_tokens, cost_pico, cache_hits)
                           VALUES (?, ?, 1, ?, ?, ?, ?)
                           ON CONFLICT(virtual_key, month) DO UPDATE SET
                               requests = requests + 1,
                               prompt_tokens = prompt_tokens + excluded.prompt_tokens,
                               completion_tokens = completion_tokens + excluded.completion_tokens,
                               cost_pico = cost_pico + excluded.cost_pico,
                               cache_hits = cache_hits + excluded.cache_hits""",
                        (entry["virtual_key"], entry["created_at"][:7], entry.get("prompt_tokens", 0),
                         entry.get("completion_tokens", 0), entry.get("cost_pico", 0),
                         1 if entry.get("cache") == "hit" else 0))
                self._db.execute("COMMIT")
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def month_spend_pico(self, virtual_key: str, month: str) -> int:
        with self._lock:
            row = self._db.execute("SELECT cost_pico FROM usage_monthly WHERE virtual_key=? AND month=?",
                                   (virtual_key, month)).fetchone()
        return row["cost_pico"] if row else 0

    def usage_summary(self, virtual_key: Optional[str], start: str, end: str) -> List[Dict[str, Any]]:
        """Aggregates served requests (billable=1) in [start, end) per key, plus rejected counts."""
        sql = """SELECT virtual_key, MAX(team) AS team,
                        SUM(billable) AS requests,
                        SUM(CASE WHEN billable=0 THEN 1 ELSE 0 END) AS rejected_or_failed,
                        COALESCE(SUM(CASE WHEN billable=1 THEN prompt_tokens END), 0) AS prompt_tokens,
                        COALESCE(SUM(CASE WHEN billable=1 THEN completion_tokens END), 0) AS completion_tokens,
                        COALESCE(SUM(CASE WHEN billable=1 THEN cost_pico END), 0) AS cost_pico,
                        SUM(CASE WHEN cache='hit' THEN 1 ELSE 0 END) AS cache_hits,
                        SUM(CASE WHEN cache='miss' THEN 1 ELSE 0 END) AS cache_misses
                 FROM request_logs WHERE created_at >= ? AND created_at < ? AND virtual_key IS NOT NULL"""
        params: List[Any] = [start, end]
        if virtual_key:
            sql += " AND virtual_key = ?"
            params.append(virtual_key)
        sql += " GROUP BY virtual_key ORDER BY virtual_key"
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def recent_logs(self, virtual_key: Optional[str], limit: int) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM request_logs"
        params: List[Any] = []
        if virtual_key:
            sql += " WHERE virtual_key = ?"
            params.append(virtual_key)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = [dict(r) for r in self._db.execute(sql, params).fetchall()]
        for r in rows:
            r["fallback"] = bool(r["fallback"])
            r["stream"] = bool(r["stream"])
            r["billable"] = bool(r["billable"])
            r["attempts"] = json.loads(r["attempts"]) if r["attempts"] else []
        return rows

    def cache_stats(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                """SELECT virtual_key, MAX(team) AS team,
                          SUM(CASE WHEN cache='hit' THEN 1 ELSE 0 END) AS hits,
                          SUM(CASE WHEN cache='miss' THEN 1 ELSE 0 END) AS misses,
                          SUM(CASE WHEN cache='bypass' THEN 1 ELSE 0 END) AS bypassed
                   FROM request_logs WHERE virtual_key IS NOT NULL AND billable=1
                   GROUP BY virtual_key ORDER BY virtual_key""").fetchall()
            entries = {r["virtual_key"]: r["n"] for r in self._db.execute(
                "SELECT virtual_key, COUNT(*) AS n FROM cache_entries GROUP BY virtual_key").fetchall()}
        out = []
        for r in rows:
            d = dict(r)
            d["entries"] = entries.get(d["virtual_key"], 0)
            out.append(d)
        return out

    # ---- cache entries -------------------------------------------------------
    def insert_cache_entry(self, virtual_key: str, model: str, context_hash: str, vector: Dict[str, float],
                           response: Dict[str, Any], created_at: str, expires_at: str, max_entries: int) -> int:
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                cur = self._db.execute(
                    """INSERT INTO cache_entries (virtual_key, model, context_hash, vector, response,
                           created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (virtual_key, model, context_hash, json.dumps(vector), json.dumps(response),
                     created_at, expires_at))
                # Evict the oldest entries beyond the per-key cap.
                self._db.execute(
                    """DELETE FROM cache_entries WHERE virtual_key = ? AND id NOT IN (
                           SELECT id FROM cache_entries WHERE virtual_key = ? ORDER BY id DESC LIMIT ?)""",
                    (virtual_key, virtual_key, max_entries))
                self._db.execute("COMMIT")
                return cur.lastrowid
            except Exception:
                self._db.execute("ROLLBACK")
                raise

    def load_cache_entries(self, virtual_key: str, now: str) -> List[Dict[str, Any]]:
        with self._lock:
            self._db.execute("DELETE FROM cache_entries WHERE expires_at <= ?", (now,))
            rows = self._db.execute(
                "SELECT * FROM cache_entries WHERE virtual_key = ? ORDER BY id", (virtual_key,)).fetchall()
        return [dict(r) for r in rows]

    def bump_cache_hit(self, entry_id: int) -> None:
        with self._lock:
            self._db.execute("UPDATE cache_entries SET hit_count = hit_count + 1 WHERE id = ?", (entry_id,))
