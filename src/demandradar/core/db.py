"""SQLite connection and numbered-migration runner."""

from __future__ import annotations

import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


# Threads opening a new database at the same moment would otherwise both try to create it.
_opening = threading.Lock()


class MigrationError(RuntimeError):
    pass


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    """Open a connection with foreign keys on and migrations applied."""
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with _opening:
            if str(path) != ":memory:":
                conn.execute("PRAGMA journal_mode = WAL")
            migrate(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _discover(directory: Path) -> list[tuple[int, Path]]:
    found: list[tuple[int, Path]] = []
    for file in sorted(directory.glob("*.sql")):
        match = _MIGRATION_NAME.match(file.name)
        if not match:
            raise MigrationError(f"bad migration file name: {file.name}")
        found.append((int(match.group(1)), file))
    versions = [v for v, _ in found]
    if len(versions) != len(set(versions)):
        raise MigrationError("duplicate migration version numbers")
    return sorted(found)


def migrate(conn: sqlite3.Connection, directory: Path = MIGRATIONS_DIR) -> list[int]:
    """Apply unapplied migrations in order. Returns the versions applied now."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    conn.commit()
    done = {r["version"] for r in conn.execute("SELECT version FROM schema_migrations")}
    applied: list[int] = []
    for version, file in _discover(directory):
        if version in done:
            continue
        sql = file.read_text(encoding="utf-8")
        try:
            # executescript commits first; wrap in an explicit transaction so a
            # failing migration leaves nothing half-applied.
            conn.executescript("BEGIN;\n" + sql + "\nCOMMIT;")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.rollback()
            raise MigrationError(f"migration {file.name} failed: {exc}") from exc
        conn.execute(
            "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
            (version, file.name, utcnow()),
        )
        conn.commit()
        applied.append(version)
    return applied


def get_or_create_salt(conn: sqlite3.Connection) -> str:
    """Per-database salt for author hashing. Created once, then stable."""
    row = conn.execute("SELECT value FROM meta WHERE key = 'author_salt'").fetchone()
    if row:
        return row["value"]
    salt = secrets.token_hex(16)
    conn.execute("INSERT INTO meta (key, value) VALUES ('author_salt', ?)", (salt,))
    conn.commit()
    return salt


def mark_work(conn: sqlite3.Connection, run_id: int, stage: str, key: str, status: str,
              reason: str | None = None) -> None:
    """Record the outcome of one unit of work, so `resume` can redo only failed and missing work."""
    conn.execute(
        "INSERT INTO work_items (run_id, stage, key, status, reason, updated_at) VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (run_id, stage, key) DO UPDATE SET status = excluded.status,"
        " reason = excluded.reason, updated_at = excluded.updated_at",
        (run_id, stage, key, status, reason, utcnow()),
    )
    conn.commit()


def start_run(conn: sqlite3.Connection, lens: str, config_hash: str) -> int:
    """Record a pipeline execution and return its id."""
    cur = conn.execute(
        "INSERT INTO runs (lens, started_at, config_hash) VALUES (?, ?, ?)", (lens, utcnow(), config_hash)
    )
    conn.commit()
    return cur.lastrowid
