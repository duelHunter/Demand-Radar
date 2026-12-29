"""Stage 2: extract claims from stored items.

One LLM call per item (post plus its comments), or several when it is too long for one: a long
discussion is split into parts, never cut. Every claim must carry a quote that
occurs verbatim in the text it cites; anything else is dropped (invariant 1).

Re-running is free: a unit of work is keyed by (item, exact part shown, prompt version),
so unchanged parts are skipped and only failed or changed ones are redone.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from typing import Callable

from ..core.budget import BudgetExceeded
from ..core.db import mark_work
from ..core.invariants import add_claim
from ..core.models import BuyerType, ClaimKind
from ..llm.client import LLM, LLMError

log = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 24_000      # per part
MAX_PIECE_CHARS = 8_000        # a longer post or comment is split
POST_REMINDER_CHARS = 600      # how much of the post later parts repeat
PARENT_NOTE_CHARS = 200        # how much of the answered comment is repeated when it is in another part
MAX_CLAIMS_PER_PART = 40       # keep in step with the extract prompt
ROLES = ("asker", "commenter", "vendor", "other")
BUYER_TYPES = tuple(str(b) for b in BuyerType) + ("unknown",)

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "source": {"type": "string"},
                    "quote": {"type": "string"},
                    "kind": {"type": "string", "enum": [str(k) for k in ClaimKind]},
                    "speaker_role": {"type": "string", "enum": list(ROLES)},
                    "buyer_type": {"type": "string", "enum": list(BUYER_TYPES)},
                },
                "required": ["source", "quote", "kind", "speaker_role", "buyer_type"],
            },
        }
    },
    "required": ["claims"],
}


@dataclass
class ExtractReport:
    items_done: int = 0
    items_skipped: int = 0     # unchanged since a successful extraction, or nothing to read
    items_failed: int = 0
    claims_kept: int = 0
    claims_dropped: int = 0    # failed the quote check or were malformed
    stopped_by_budget: bool = False


def _pieces(text: str) -> list[str]:
    """The text in pieces of at most MAX_PIECE_CHARS, split at a paragraph, line, sentence or word."""
    out = []
    while len(text) > MAX_PIECE_CHARS:
        for mark in ("\n\n", "\n", ". ", " "):
            at = text.rfind(mark, MAX_PIECE_CHARS // 2, MAX_PIECE_CHARS)
            if at > 0:
                at += len(mark)
                break
        else:
            at = MAX_PIECE_CHARS
        out.append(text[:at])
        text = text[at:]
    return [*out, text]


def _in_thread_order(comments: list[sqlite3.Row]) -> list[sqlite3.Row]:
    """Best-scored threads first, each reply right after what it answers."""
    children: dict[int | None, list[sqlite3.Row]] = {}
    for c in sorted(comments, key=lambda c: (c["score"] is None, -(c["score"] or 0), c["id"])):
        children.setdefault(c["parent_id"], []).append(c)
    out: list[sqlite3.Row] = []
    stack = children.get(None, [])[::-1]
    while stack:
        c = stack.pop()
        out.append(c)
        stack.extend(children.get(c["id"], [])[::-1])
    return out


def build_item_prompts(conn: sqlite3.Connection, item_id: int) -> list[str]:
    """The text the model sees for one item, in as many parts as it takes to show all of it.
    Empty if there is nothing to read. Only comments by bots are left out."""
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        return []
    rows = _in_thread_order(conn.execute(
        "SELECT id, parent_id, score, body, flag FROM comments WHERE item_id = ?", (item_id,)).fetchall())
    comments = [c for c in rows if c["flag"] != "bot"]
    bodies = {c["id"]: c["body"] for c in comments}
    title, body = (item["title"] or "").strip(), (item["body"] or "").strip()
    if not title and not body and not comments:
        return []
    where = item["source"] + (f" / {item['community']}" if item["community"] else "")
    head = f"Source: {where}\n\n[title]\n{title}\n\n"
    first, *more = _pieces(body)
    reminder = body[:POST_REMINDER_CHARS]
    parts: list[list[str]] = [[f"{head}[post]\n{first}"]]
    shown: set[int] = set()            # comments in the current part
    used = len(parts[0][0])

    def add(make: Callable[[], str]) -> None:
        nonlocal used
        block = make()
        if used + len(block) > MAX_PROMPT_CHARS:
            label = "[post] (start only)" if len(reminder) < len(body) else "[post]"
            parts.append([f"{head}{label}\n{reminder}"])
            shown.clear()
            used = len(parts[-1][0])
            block = make()             # what it answers may now be in an earlier part
        parts[-1].append(block)
        used += len(block) + 2

    for piece in more:
        add(lambda: f"[post] (continued)\n{piece}")
    for c in comments:
        for n, piece in enumerate(_pieces(c["body"])):
            def block() -> str:
                parent = c["parent_id"]
                meta = " (continued)" if n else ""
                if parent and not n:
                    meta += f" (reply to c{parent}"
                    if parent in bodies and parent not in shown:
                        meta += f', which said: "{" ".join(bodies[parent].split())[:PARENT_NOTE_CHARS]}"'
                    meta += ")"
                meta += f" (score {c['score']})" if c["score"] is not None else ""
                return f"[c{c['id']}]{meta}\n{piece}"
            add(block)
        shown.add(c["id"])
    return ["\n\n".join(p) for p in parts]


def _validate(data: object) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("claims"), list):
        raise ValueError("response has no 'claims' list")
    return data["claims"]


def _already_done(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM work_items WHERE stage = 'extract' AND key = ? AND status = 'done'", (key,)
    ).fetchone() is not None


def _is_promotional(conn: sqlite3.Connection, item_id: int, comment_id: int | None, role: object) -> bool:
    if role == "vendor":
        return True
    row = conn.execute(
        "SELECT i.flag IS NOT NULL OR c.flag IS NOT NULL AS promo FROM items i"
        " LEFT JOIN comments c ON c.id = ? WHERE i.id = ?", (comment_id, item_id)).fetchone()
    return bool(row["promo"])


def _store_claims(conn: sqlite3.Connection, item_id: int, raw_claims: list, version: str) -> tuple[int, int]:
    kept = dropped = 0
    valid_kinds = {str(k) for k in ClaimKind}
    if len(raw_claims) > MAX_CLAIMS_PER_PART:
        dropped = len(raw_claims) - MAX_CLAIMS_PER_PART
        log.warning("item %s: %d claims over the limit were not kept", item_id, dropped)
    for raw in raw_claims[:MAX_CLAIMS_PER_PART]:
        if not isinstance(raw, dict):
            dropped += 1
            continue
        kind, quote, source = raw.get("kind"), raw.get("quote"), raw.get("source")
        if kind not in valid_kinds or not isinstance(quote, str) or not isinstance(source, str):
            dropped += 1
            continue
        source = source.strip().strip("[]")
        if source in ("post", "title"):
            comment_id = None
        elif source.startswith("c") and source[1:].isdigit():
            comment_id = int(source[1:])
        else:
            dropped += 1
            continue
        if kind != ClaimKind.COMPETITOR_MENTION and _is_promotional(
                conn, item_id, comment_id, raw.get("speaker_role")):
            dropped += 1                      # sellers and bots only count as competitor evidence
            continue
        exists = conn.execute(
            "SELECT 1 FROM claims WHERE item_id = ?1 AND comment_id IS ?2 AND (quote = ?3 OR"
            " (kind = ?4 AND ?3 != '' AND (instr(quote, ?3) OR instr(?3, quote))))",
            (item_id, comment_id, quote.strip(), kind),
        ).fetchone()
        if exists:
            continue                          # same claim, maybe quoted longer or shorter; not a loss
        buyer = raw.get("buyer_type")
        claim_id = add_claim(
            conn, item_id=item_id, comment_id=comment_id, quote=quote, kind=kind,
            extractor_version=version,
            role=raw.get("speaker_role") if raw.get("speaker_role") in ROLES else None,
            buyer_type=buyer if buyer in BUYER_TYPES and buyer != "unknown" else None,
        )
        if claim_id is None:
            dropped += 1
        else:
            kept += 1
    conn.commit()
    return kept, dropped


def extract_items(
    conn: sqlite3.Connection,
    llm: LLM,
    *,
    run_id: int,
    system_prompt: str,
    version: str,
    model: str,
    item_ids: list[int] | None = None,
) -> ExtractReport:
    """Extract claims for the given items (default: every item). Never raises for one bad item."""
    if item_ids is None:
        item_ids = [r["id"] for r in conn.execute("SELECT id FROM items ORDER BY id")]
    report = ExtractReport()
    for item_id in item_ids:
        prompts = build_item_prompts(conn, item_id)
        done = failed = 0
        for prompt in prompts:
            key = f"{item_id}:{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:16]}:{version}"
            if _already_done(conn, key):
                continue
            try:
                response = llm.complete_json(stage="extract", model=model, system=system_prompt,
                                             prompt=prompt, schema=EXTRACT_SCHEMA)
                raw_claims = _validate(response.data)
            except BudgetExceeded:
                report.stopped_by_budget = True
                return report
            except (LLMError, ValueError) as exc:
                log.warning("extract failed for item %s: %s", item_id, exc)
                mark_work(conn, run_id, "extract", key, "failed", str(exc)[:500])
                failed += 1
                continue
            kept, dropped = _store_claims(conn, item_id, raw_claims, version)
            mark_work(conn, run_id, "extract", key, "done", f"kept={kept} dropped={dropped}")
            done += 1
            report.claims_kept += kept
            report.claims_dropped += dropped
        if failed:
            report.items_failed += 1           # its other parts are kept and not read again
        elif done:
            report.items_done += 1
        else:
            report.items_skipped += 1
    return report
