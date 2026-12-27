"""Flag promotional posts and comments at ingest, using the lens's ignore rules.

Flagged text is kept, but only as competitor evidence. A flag already set is never changed.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Iterable

from ..core.db import get_or_create_salt
from ..core.invariants import hash_author
from ..core.lens import IgnoreRules
from ..core.models import ItemFlag


def _any(patterns: Iterable[re.Pattern[str]], text: str | None) -> bool:
    return bool(text) and any(p.search(text) for p in patterns)


def classify(rules: IgnoreRules, *, title: str | None, text: str | None, author_hash: str | None,
             bot_hashes: frozenset[str] = frozenset()) -> ItemFlag | None:
    if (author_hash and author_hash in bot_hashes) or _any(rules.bot_text, text):
        return ItemFlag.BOT
    if _any(rules.vendor_title, title) or _any(rules.vendor_text, text):
        return ItemFlag.VENDOR
    return None


def bot_hashes(conn: sqlite3.Connection, rules: IgnoreRules) -> frozenset[str]:
    salt = get_or_create_salt(conn)
    return frozenset(hash_author(name, salt) for name in rules.bot_authors)


def flag_item(conn: sqlite3.Connection, item_id: int, rules: IgnoreRules) -> None:
    """Flag one stored item and its comments."""
    bots = bot_hashes(conn, rules)
    item = conn.execute("SELECT title, body, author_hash FROM items WHERE id = ?", (item_id,)).fetchone()
    flag = classify(rules, title=item["title"], text=item["body"], author_hash=item["author_hash"], bot_hashes=bots)
    if flag:
        conn.execute("UPDATE items SET flag = ? WHERE id = ? AND flag IS NULL", (str(flag), item_id))
    for c in conn.execute("SELECT id, body, author_hash FROM comments WHERE item_id = ? AND flag IS NULL",
                          (item_id,)).fetchall():
        flag = classify(rules, title=None, text=c["body"], author_hash=c["author_hash"], bot_hashes=bots)
        if flag:
            conn.execute("UPDATE comments SET flag = ? WHERE id = ?", (str(flag), c["id"]))
    conn.commit()
