"""Willingness-to-pay mining: look for prices, spending and costs tied to one idea.

The evidence ladder, strongest first: direct ("I'd pay"), spend (already pays for a workaround),
market (paid competitors exist), cost (hours or money lost). Frustration alone counts for nothing.
Finding nothing leaves the idea `unproven`, which is neutral.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..core.lens import PAYMENT_KINDS
from ..core.models import ClaimKind, PaymentStatus, Stance
from ..sources.base import ItemData, SourceError
from ..sources.flagging import flag_item
from ..sources.ingest import save_thread
from ..stages.cluster import payment_status_from_claims
from ..stages.collect import QUERIES_SCHEMA, candidate_line, clean_queries
from ..stages.score import ScoredIdea
from .base import Research, Validator

SEARCH_LIMIT = 15
MAX_CANDIDATES = 40
MAX_QUOTES = 12
MAX_QUOTE_CHARS = 200

SEARCH_SCHEMA = {"type": "object", "properties": {"queries": QUERIES_SCHEMA}, "required": ["queries"]}
CHOOSE_SCHEMA = {
    "type": "object",
    "properties": {"read": {"type": "array", "items": {"type": "string"}}},
    "required": ["read"],
}


def _answer(data: object, field: str) -> list:
    if not isinstance(data, dict) or not isinstance(data.get(field), list):
        raise ValueError(f"response has no {field!r} list")
    return data[field]


def _describe(conn: sqlite3.Connection, idea_id: int) -> str:
    idea = conn.execute("SELECT title, problem FROM ideas WHERE id = ?", (idea_id,)).fetchone()

    def quotes(kinds: tuple[ClaimKind, ...], empty: str) -> list[str]:
        marks = ",".join("?" * len(kinds))
        rows = conn.execute(
            f"SELECT e.kind, e.quote FROM idea_claims ic JOIN claim_evidence e ON e.claim_id = ic.claim_id"
            f" WHERE ic.idea_id = ? AND e.kind IN ({marks}) ORDER BY e.claim_id LIMIT ?",
            (idea_id, *(str(k) for k in kinds), MAX_QUOTES)).fetchall()
        return [f"- [{r['kind']}] \"{r['quote'][:MAX_QUOTE_CHARS]}\"" for r in rows] or [empty]

    return "\n".join([
        f"IDEA: {idea['title']}", f"PROBLEM: {idea['problem'] or ''}",
        "", "EXISTING TOOLS MENTIONED:", *quotes((ClaimKind.COMPETITOR_MENTION,), "(none)"),
        "", "PAYMENT EVIDENCE SO FAR:", *quotes(PAYMENT_KINDS, "(none)"),
    ])


class WtpValidator(Validator):
    name = "wtp"

    def wants(self, idea: ScoredIdea) -> bool:
        return idea.payment_status != PaymentStatus.PROVEN

    def gather(self, research: Research, idea_id: int) -> dict[str, Any]:
        conn, source, limits = research.conn, research.source, research.limits
        about = _describe(conn, idea_id)

        def ask(task: str, schema: dict[str, Any]) -> object:
            return research.llm.complete_json(stage="validate", model=research.model,
                                              system=research.lens.prompts["wtp"],
                                              prompt=f"{about}\n\n{task}", schema=schema).data

        answer = ask(f"TASK: SEARCH\nReturn up to {limits.queries_per_idea} queries.", SEARCH_SCHEMA)
        queries = clean_queries(_answer(answer, "queries"))[:limits.queries_per_idea]
        if not queries:
            raise ValueError("no usable queries were proposed")

        known = {r["external_id"] for r in
                 conn.execute("SELECT external_id FROM items WHERE source = ?", (source.name,))}
        candidates: dict[str, ItemData] = {}
        searches = []
        for query, community in queries:
            # A failed search raises: claiming "nothing found" after a broken search would be wrong.
            result = source.search(query, scope=community or None, limit=SEARCH_LIMIT)
            for item in result.items:
                if item.external_id not in known:
                    known.add(item.external_id)
                    candidates[f"T{len(candidates) + 1}"] = item
            searches.append({"query": query, "community": community, "found": len(result.items)})

        shown = dict(list(candidates.items())[:MAX_CANDIDATES])
        chosen: list[str] = []
        if shown:
            lines = [candidate_line(label, item, research.lens.ignore) for label, item in shown.items()]
            answer = ask(f"TASK: CHOOSE\nReturn up to {limits.reads_per_idea} labels.\n\nCANDIDATES:\n"
                         + "\n".join(lines), CHOOSE_SCHEMA)
            labels = [x for x in _answer(answer, "read") if isinstance(x, str) and x in shown]
            chosen = list(dict.fromkeys(labels))[:limits.reads_per_idea]

        read = 0
        error: SourceError | None = None
        for label in chosen:
            try:
                thread = source.fetch_thread(shown[label].external_id)
            except SourceError as exc:      # one deleted thread must not block the idea
                error = exc
                continue
            flag_item(conn, save_thread(conn, thread), research.lens.ignore)
            read += 1
        if error is not None and not read:
            raise error
        return {"source": source.name, "searches": searches, "threads_read": read,
                "reads_failed": len(chosen) - read}

    def assess(self, conn: sqlite3.Connection, idea_id: int, notes: dict[str, Any]) -> dict[str, Any]:
        claims: dict[str, list[int]] = {}
        for r in conn.execute(
                "SELECT e.kind, e.claim_id FROM idea_claims ic JOIN claim_evidence e ON e.claim_id = ic.claim_id"
                " WHERE ic.idea_id = ? AND ic.stance = ? AND e.promotional = 0 ORDER BY e.claim_id",
                (idea_id, str(Stance.SUPPORTS))):
            claims.setdefault(r["kind"], []).append(r["claim_id"])
        ladder = {str(k): claims[str(k)] for k in PAYMENT_KINDS if str(k) in claims}
        return {**notes, "payment_status": str(payment_status_from_claims(conn, idea_id)),
                "strongest": next(iter(ladder), None), "claims": ladder}
