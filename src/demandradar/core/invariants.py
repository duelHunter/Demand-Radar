"""The four enforced invariants from the spec, as plain code over the database.

1. Quote check      - a claim is stored only if its quote is verbatim in its source text.
2. Citation check   - reviews may cite only claim IDs that belong to that idea.
3. Independence     - computed from the data, never typed.
4. Privacy          - authors are salted hashes, never raw usernames.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import sqlite3
from dataclasses import dataclass
from typing import Iterable

from .models import DEMAND_KINDS, ClaimKind, Stance

log = logging.getLogger(__name__)

_WS = re.compile(r"\s+")


# --- 4. Privacy -------------------------------------------------------------


def hash_author(username: str, salt: str) -> str:
    """Stable, salted, one-way label for an author. Case-insensitive on the username."""
    digest = hmac.new(salt.encode("utf-8"), username.strip().lower().encode("utf-8"), hashlib.sha256)
    return digest.hexdigest()[:16]


# --- 1. Quote check ---------------------------------------------------------


def _normalize(text: str) -> str:
    # Only whitespace runs are collapsed (line breaks and spacing differ between
    # a rendered quote and stored markdown). Case and punctuation must match.
    return _WS.sub(" ", text).strip()


def quote_in_text(quote: str, text: str) -> bool:
    """True if quote occurs verbatim (modulo whitespace runs) in text. Empty quotes fail."""
    q = _normalize(quote)
    return bool(q) and q in _normalize(text)


def source_texts(conn: sqlite3.Connection, item_id: int, comment_id: int | None) -> tuple[str, ...]:
    """The texts a quote may come from: the cited comment (which must belong to the item), or
    the item's title and body. They stay separate so a quote can never span both."""
    if comment_id is None:
        row = conn.execute("SELECT title, body FROM items WHERE id = ?", (item_id,)).fetchone()
    else:
        row = conn.execute(
            "SELECT body FROM comments WHERE id = ? AND item_id = ?", (comment_id, item_id)
        ).fetchone()
    return () if row is None else tuple(t for t in row if t)


def add_claim(
    conn: sqlite3.Connection,
    *,
    item_id: int,
    comment_id: int | None,
    quote: str,
    kind: ClaimKind | str,
    extractor_version: str,
    role: str | None = None,
    buyer_type: str | None = None,
) -> int | None:
    """Store a claim only if its quote verifies. Returns the claim id, or None if dropped."""
    if not any(quote_in_text(quote, text) for text in source_texts(conn, item_id, comment_id)):
        log.warning(
            "dropped claim: quote not found in source (item=%s comment=%s quote=%r)",
            item_id, comment_id, quote[:80],
        )
        return None
    cur = conn.execute(
        "INSERT INTO claims (item_id, comment_id, quote, kind, role, buyer_type, extractor_version)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (item_id, comment_id, quote.strip(), str(kind), role, buyer_type, extractor_version),
    )
    return cur.lastrowid


# --- 2. Citation check ------------------------------------------------------


class CitationError(ValueError):
    def __init__(self, idea_id: int, bad_ids: set[int]):
        super().__init__(f"idea {idea_id} cited claim ids that do not belong to it: {sorted(bad_ids)}")
        self.idea_id = idea_id
        self.bad_ids = bad_ids


def invalid_citations(conn: sqlite3.Connection, idea_id: int, cited: Iterable[int]) -> set[int]:
    """Cited claim IDs that do not exist or are not linked to the idea."""
    cited = set(cited)
    if not cited:
        return set()
    marks = ",".join("?" * len(cited))
    valid = {
        r["claim_id"]
        for r in conn.execute(
            f"SELECT claim_id FROM idea_claims WHERE idea_id = ? AND claim_id IN ({marks})",
            (idea_id, *cited),
        )
    }
    return cited - valid


def require_valid_citations(conn: sqlite3.Connection, idea_id: int, cited: Iterable[int]) -> None:
    bad = invalid_citations(conn, idea_id, cited)
    if bad:
        raise CitationError(idea_id, bad)


# --- 3. Independence --------------------------------------------------------


@dataclass(frozen=True)
class Independence:
    threads: int   # distinct source documents with supporting demand claims
    authors: int   # distinct author hashes behind those claims
    sources: int   # distinct sources (e.g. reddit, chrome_web_store)

    @property
    def independent_discussions(self) -> int:
        """Conservative count: one author across many threads is still one voice, and
        many authors in one thread is still one discussion."""
        return min(self.threads, self.authors)


def independence(conn: sqlite3.Connection, idea_id: int) -> Independence:
    """Independence of an idea's supporting demand evidence.

    Counts only claims with stance 'supports' and a demand kind, and skips anything
    promotional (vendors and bots). Claims whose author is unknown add no authors.
    """
    kinds = sorted(str(k) for k in DEMAND_KINDS)
    marks = ",".join("?" * len(kinds))
    row = conn.execute(
        f"""
        SELECT COUNT(DISTINCT e.item_id)     AS threads,
               COUNT(DISTINCT e.author_hash) AS authors,
               COUNT(DISTINCT e.source)      AS sources
        FROM idea_claims ic
        JOIN claim_evidence e ON e.claim_id = ic.claim_id
        WHERE ic.idea_id = ?
          AND ic.stance = ?
          AND e.kind IN ({marks})
          AND e.promotional = 0
        """,
        (idea_id, str(Stance.SUPPORTS), *kinds),
    ).fetchone()
    return Independence(row["threads"], row["authors"], row["sources"])
