"""An idea's evidence, made safe to show. Used by the report and by the interface.

Quotes come from strangers: usernames are masked and only plain web links are kept. Escaping for
the output format is left to each renderer.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from urllib.parse import quote as url_quote, urlsplit

from ..core.invariants import quote_in_text
from ..core.models import DEMAND_KINDS, ClaimKind

_USERNAME = re.compile(r"(?<![\w/])(/?u/|(?:https?://)?(?:\w+\.)?reddit\.com/u(?:ser)?/)[A-Za-z0-9_-]+", re.IGNORECASE)
_PROFILE = re.compile(r"\bu_[A-Za-z0-9_-]+|/u(?:ser)?/", re.IGNORECASE)   # posts on a user's own profile page
_LABELS = {
    "explicit_demand": "asks for a solution", "implicit_demand": "describes the problem",
    "wtp_direct": "would pay", "wtp_spend": "already pays for a workaround",
    "wtp_market": "paid product exists", "wtp_cost": "cost of the problem",
    "competitor_mention": "existing tool", "counter_evidence": "evidence against",
}
_PAYMENT = {str(k) for k in ClaimKind if str(k).startswith("wtp_")}
_DEMAND_ONLY = {str(k) for k in DEMAND_KINDS} - _PAYMENT


def mask(text: str | None) -> str:
    """Untrusted text as one line, with usernames masked. Not escaped."""
    return _USERNAME.sub("[user]", " ".join((text or "").split()))


def safe_url(url: str | None) -> str | None:
    """An encoded http(s) URL, or None if it is unsafe to link or names a user."""
    try:
        parts = urlsplit(url or "")
        ok = parts.scheme in ("http", "https") and bool(parts.netloc) and not _PROFILE.search(url or "")
    except ValueError:
        ok = False
    return url_quote(url, safe=":/?&=%#+,;@~-._") if ok else None


def place(row: sqlite3.Row) -> str:
    community = row["community"]
    if community and community.lower().startswith("u_"):
        community = "user profile"
    return f"{row['source']} / {community}" if community else row["source"]


@dataclass(frozen=True)
class Quote:
    claim_id: int
    text: str
    notes: tuple[str, ...]     # the kind of evidence, who said it, and anything that weakens it
    where: str
    url: str | None
    date: str | None


@dataclass(frozen=True)
class Evidence:
    demand: tuple[Quote, ...]
    payment: tuple[Quote, ...]
    tools: tuple[Quote, ...]
    against: tuple[Quote, ...]


def _quote(row: sqlite3.Row) -> Quote:
    notes = [_LABELS[row["kind"]]]
    if row["role"]:
        notes.append(row["role"])
    if row["comment_id"] is None and not quote_in_text(row["quote"], row["item_body"]):
        notes.append("title only")
    if row["promotional"]:
        notes.append("promotional source")
    return Quote(row["claim_id"], mask(row["quote"]), tuple(notes),
                 mask(f"{place(row)}: {row['title'] or 'untitled'}"), safe_url(row["url"]),
                 row["created_at"][:10] if row["created_at"] else None)


def idea_evidence(conn: sqlite3.Connection, idea_id: int) -> Evidence:
    rows = conn.execute(
        "SELECT e.*, ic.stance FROM idea_claims ic JOIN claim_evidence e ON e.claim_id = ic.claim_id"
        " WHERE ic.idea_id = ? ORDER BY e.item_id, e.claim_id", (idea_id,)).fetchall()
    honest = [r for r in rows if not r["promotional"]]
    supporting = [r for r in honest if r["stance"] == "supports"]

    def group(chosen: list[sqlite3.Row]) -> tuple[Quote, ...]:
        return tuple(_quote(r) for r in chosen)

    return Evidence(
        demand=group([r for r in supporting if r["kind"] in _DEMAND_ONLY]),
        payment=group([r for r in supporting if r["kind"] in _PAYMENT]),
        tools=group([r for r in rows if r["kind"] == "competitor_mention"]),
        against=group([r for r in honest if r["stance"] == "contradicts"]),
    )


def payment_search(conn: sqlite3.Connection, idea_id: int) -> str | None:
    """What targeted research was done for payment evidence, or None if there was none."""
    row = conn.execute("SELECT result, created_at FROM validations WHERE idea_id = ? AND validator = 'wtp'"
                       " ORDER BY id DESC LIMIT 1", (idea_id,)).fetchone()
    if row is None:
        return None
    result = json.loads(row["result"])
    return (f"{len(result['searches'])} targeted search(es) of {result['source']} and"
            f" {result['threads_read']} more discussion(s) read on {row['created_at'][:10]}")


@dataclass(frozen=True)
class Point:
    text: str
    claim_ids: tuple[int, ...]


@dataclass(frozen=True)
class Side:
    points: tuple[Point, ...]
    verdict: str


def idea_review(conn: sqlite3.Connection, idea_id: int) -> dict[str, Side] | None:
    """The panel's arguments by agent, or None if the idea has not been reviewed."""
    linked = {r["claim_id"] for r in conn.execute("SELECT claim_id FROM idea_claims WHERE idea_id = ?", (idea_id,))}
    rows = conn.execute("SELECT agent, argument, cited_claim_ids, verdict FROM reviews WHERE idea_id = ? ORDER BY id",
                        (idea_id,)).fetchall()
    sides = {}
    for agent in ("advocate", "skeptic"):
        mine = [r for r in rows if r["agent"] == agent]
        if mine:          # a quote may have been removed since, so only existing ones are listed
            sides[agent] = Side(tuple(Point(mask(r["argument"]), tuple(
                c for c in json.loads(r["cited_claim_ids"]) if c in linked)) for r in mine), mask(mine[0]["verdict"]))
    return sides or None


@dataclass(frozen=True)
class PartlyRead:
    title: str
    where: str
    url: str | None
    read: int
    total: int         # Reddit's own count, which includes removed and filtered comments
    hidden: int        # of the missing ones, those that exist but could not be loaded


@dataclass(frozen=True)
class Coverage:
    """How many of the comments that sources report were read."""

    read: int
    total: int
    partly: tuple[PartlyRead, ...]     # biggest gap first


def comment_coverage(conn: sqlite3.Connection) -> Coverage:
    read = total = 0
    partly = []
    for r in conn.execute(
            "SELECT i.source, i.community, i.title, i.url, i.engagement, i.comments_hidden,"
            " (SELECT COUNT(*) FROM comments c WHERE c.item_id = i.id) AS n FROM items i ORDER BY i.id"):
        hidden = r["comments_hidden"] or 0
        count = max(r["n"] + hidden, r["engagement"] or 0)
        read, total = read + r["n"], total + count
        if r["n"] < count:
            partly.append(PartlyRead(mask(r["title"]) or "untitled", place(r), safe_url(r["url"]), r["n"], count, hidden))
    return Coverage(read, total, tuple(sorted(partly, key=lambda p: p.read - p.total)))
