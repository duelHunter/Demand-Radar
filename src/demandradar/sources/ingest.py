"""Persist source data into the evidence database. Idempotent: re-saving changes nothing new."""

from __future__ import annotations

import sqlite3

from ..core.db import utcnow
from .base import ItemData, Thread


def save_item(conn: sqlite3.Connection, item: ItemData) -> int:
    """Insert or update an item and return its id.

    A search page can leave the body empty, so an empty incoming body never overwrites
    a body we already have. A flag set by ingest rules is never touched here.
    """
    conn.execute(
        """
        INSERT INTO items (source, external_id, url, title, author_hash, created_at,
                           engagement, body, fetched_at, community)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (source, external_id) DO UPDATE SET
            url         = COALESCE(excluded.url, items.url),
            title       = COALESCE(excluded.title, items.title),
            author_hash = COALESCE(excluded.author_hash, items.author_hash),
            created_at  = COALESCE(excluded.created_at, items.created_at),
            engagement  = COALESCE(excluded.engagement, items.engagement),
            body        = CASE WHEN excluded.body != '' THEN excluded.body ELSE items.body END,
            community   = COALESCE(excluded.community, items.community),
            fetched_at  = excluded.fetched_at
        """,
        (item.source, item.external_id, item.url, item.title, item.author_hash,
         item.created_at, item.engagement, item.body, utcnow(), item.community),
    )
    row = conn.execute(
        "SELECT id FROM items WHERE source = ? AND external_id = ?", (item.source, item.external_id)
    ).fetchone()
    return row["id"]


def save_thread(conn: sqlite3.Connection, thread: Thread) -> int:
    """Save an item and its comments, resolving parent links. Returns the item id."""
    item_id = save_item(conn, thread.item)
    ids: dict[str, int] = {}
    # Two passes so a reply can be saved before its parent appears in the list.
    for c in thread.comments:
        conn.execute(
            """
            INSERT INTO comments (item_id, external_id, author_hash, body, score)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (item_id, external_id) WHERE external_id IS NOT NULL DO UPDATE SET
                body = excluded.body, score = excluded.score,
                author_hash = COALESCE(excluded.author_hash, comments.author_hash)
            """,
            (item_id, c.external_id, c.author_hash, c.body, c.score),
        )
    for row in conn.execute(
        "SELECT id, external_id FROM comments WHERE item_id = ? AND external_id IS NOT NULL", (item_id,)
    ):
        ids[row["external_id"]] = row["id"]
    for c in thread.comments:
        parent = ids.get(c.parent_external_id) if c.parent_external_id else None
        conn.execute("UPDATE comments SET parent_id = ? WHERE id = ?", (parent, ids[c.external_id]))
    conn.execute("UPDATE items SET comments_hidden = ?, comments_retry = ? WHERE id = ?",
                 (thread.hidden, int(thread.retry), item_id))
    conn.commit()
    return item_id
