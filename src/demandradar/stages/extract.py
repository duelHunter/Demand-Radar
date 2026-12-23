"""Stage 2: extract claims from stored items.

One LLM call per item (post plus its comments). Every claim must carry a quote that
occurs verbatim in the text it cites; anything else is dropped (invariant 1).

Re-running is free: a unit of work is keyed by (item, exact prompt shown, prompt version),
so unchanged items are skipped and only failed or changed ones are redone.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass

from ..core.budget import BudgetExceeded
from ..core.db import utcnow
from ..core.invariants import add_claim
from ..core.models import BuyerType, ClaimKind, ItemFlag
from ..llm.client import LLM, LLMError

log = logging.getLogger(__name__)

MAX_POST_CHARS = 8_000
MAX_COMMENT_CHARS = 1_500
MAX_PROMPT_CHARS = 24_000
MAX_CLAIMS_PER_ITEM = 12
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


def build_item_prompt(conn: sqlite3.Connection, item_id: int) -> str | None:
    """The text the model sees for one item, or None if there is nothing to read."""
    item = conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
    if item is None:
        return None
    comments = conn.execute(
        "SELECT id, parent_id, score, body FROM comments WHERE item_id = ?"
        " ORDER BY score IS NULL, score DESC, id",
        (item_id,),
    ).fetchall()
    body = (item["body"] or "").strip()
    if not body and not comments:
        return None
    where = item["source"] + (f" / {item['community']}" if item["community"] else "")
    parts = [f"Source: {where}", f"Title: {item['title'] or ''}", "", "[post]", body[:MAX_POST_CHARS]]
    used = sum(len(p) for p in parts)
    for c in comments:
        meta = f" (reply to c{c['parent_id']})" if c["parent_id"] else ""
        meta += f" (score {c['score']})" if c["score"] is not None else ""
        block = f"[c{c['id']}]{meta}\n{c['body'][:MAX_COMMENT_CHARS]}"
        if used + len(block) > MAX_PROMPT_CHARS:
            break
        parts += ["", block]
        used += len(block)
    return "\n".join(parts)


def _validate(data: object) -> list[dict]:
    if not isinstance(data, dict) or not isinstance(data.get("claims"), list):
        raise ValueError("response has no 'claims' list")
    return data["claims"]


def _mark(conn: sqlite3.Connection, run_id: int, key: str, status: str, reason: str | None) -> None:
    conn.execute(
        "INSERT INTO work_items (run_id, stage, key, status, reason, updated_at) VALUES (?, 'extract', ?, ?, ?, ?)"
        " ON CONFLICT (run_id, stage, key) DO UPDATE SET status = excluded.status,"
        " reason = excluded.reason, updated_at = excluded.updated_at",
        (run_id, key, status, reason, utcnow()),
    )
    conn.commit()


def _already_done(conn: sqlite3.Connection, key: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM work_items WHERE stage = 'extract' AND key = ? AND status = 'done'", (key,)
    ).fetchone() is not None


def _store_claims(conn: sqlite3.Connection, item_id: int, raw_claims: list, version: str,
                  flag: str | None) -> tuple[int, int]:
    kept = dropped = 0
    valid_kinds = {str(k) for k in ClaimKind}
    for raw in raw_claims[:MAX_CLAIMS_PER_ITEM]:
        if not isinstance(raw, dict):
            dropped += 1
            continue
        kind, quote, source = raw.get("kind"), raw.get("quote"), raw.get("source")
        if kind not in valid_kinds or not isinstance(quote, str) or not isinstance(source, str):
            dropped += 1
            continue
        if flag is not None and kind != ClaimKind.COMPETITOR_MENTION:
            dropped += 1                      # vendor/bot posts only count as competitor evidence
            continue
        source = source.strip().strip("[]")
        if source == "post":
            comment_id = None
        elif source.startswith("c") and source[1:].isdigit():
            comment_id = int(source[1:])
        else:
            dropped += 1
            continue
        exists = conn.execute(
            "SELECT 1 FROM claims WHERE item_id = ? AND comment_id IS ? AND quote = ?",
            (item_id, comment_id, quote.strip()),
        ).fetchone()
        if exists:
            continue                          # same claim from an earlier pass; not a loss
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
        prompt = build_item_prompt(conn, item_id)
        if prompt is None:
            report.items_skipped += 1
            continue
        key = f"{item_id}:{hashlib.sha256(prompt.encode('utf-8')).hexdigest()[:16]}:{version}"
        if _already_done(conn, key):
            report.items_skipped += 1
            continue
        try:
            response = llm.complete_json(stage="extract", model=model, system=system_prompt,
                                         prompt=prompt, schema=EXTRACT_SCHEMA)
            raw_claims = _validate(response.data)
        except BudgetExceeded:
            report.stopped_by_budget = True
            break
        except (LLMError, ValueError) as exc:
            log.warning("extract failed for item %s: %s", item_id, exc)
            _mark(conn, run_id, key, "failed", str(exc)[:500])
            report.items_failed += 1
            continue
        flag = conn.execute("SELECT flag FROM items WHERE id = ?", (item_id,)).fetchone()["flag"]
        kept, dropped = _store_claims(conn, item_id, raw_claims, version, flag)
        _mark(conn, run_id, key, "done", f"kept={kept} dropped={dropped}")
        report.items_done += 1
        report.claims_kept += kept
        report.claims_dropped += dropped
    return report
