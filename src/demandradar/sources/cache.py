"""Response cache below the Source interface. Backed by the `cache` table.

Key = hash of (source, tool, params). A hit that has not expired costs nothing.
The cached responses also form a raw archive the quote check can be verified against.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Callable


def clean_params(params: dict[str, Any]) -> dict[str, Any]:
    """Drop None values so an omitted argument and an explicit None share a key."""
    return {k: v for k, v in params.items() if v is not None}


def make_key(source: str, tool: str, params: dict[str, Any]) -> str:
    canonical = json.dumps([source, tool, clean_params(params)], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Cache:
    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime] = _now):
        self.conn = conn
        self.clock = clock

    def get(self, key: str, *, any_age: bool = False) -> tuple[bool, Any]:
        """Returns (True, response) on a live hit, else (False, None). Expired rows are misses
        unless `any_age` is set."""
        row = self.conn.execute(
            "SELECT response_json, fetched_at, ttl FROM cache WHERE key = ?", (key,)
        ).fetchone()
        if row is None:
            return False, None
        age = (self.clock() - datetime.fromisoformat(row["fetched_at"])).total_seconds()
        if age >= row["ttl"] and not any_age:
            return False, None
        return True, json.loads(row["response_json"])

    def put(self, key: str, source: str, tool: str, params: dict[str, Any], response: Any, ttl: int) -> None:
        """Store a response. A ttl of 0 or less means do not cache."""
        if ttl <= 0:
            return
        request = {"tool": tool, "params": clean_params(params)}
        self.conn.execute(
            "INSERT OR REPLACE INTO cache (key, source, request_json, response_json, fetched_at, ttl)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (key, source, json.dumps(request, sort_keys=True), json.dumps(response),
             self.clock().isoformat(timespec="seconds"), ttl),
        )
        self.conn.commit()  # commit now so an interrupted run keeps what it paid for
