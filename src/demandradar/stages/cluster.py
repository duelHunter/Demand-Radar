"""Stage 3: group claims into candidate ideas.

Done by the LLM in batches (no embeddings are available), in two passes:
  1. demand claims, which may create new ideas;
  2. competitor and counter-evidence claims, which may only join an existing idea.
A claim already linked to an idea is never re-clustered, so results are stable across runs
and manual merges stick. Everything that can be computed (stance, payment status, buyer
type, independence) is computed in code from the stored claims, not by the model.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter
from dataclasses import dataclass

from ..core.budget import BudgetExceeded
from ..core.db import utcnow
from ..core.models import DEMAND_KINDS, ClaimKind, PaymentStatus, Stance
from ..llm.client import LLM, LLMError

log = logging.getLogger(__name__)

BATCH_SIZE = 40
MAX_CONTEXT_IDEAS = 100
MAX_QUOTE_CHARS = 300

CLUSTER_SCHEMA = {
    "type": "object",
    "properties": {
        "new_ideas": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "title": {"type": "string"},
                    "problem": {"type": "string"},
                },
                "required": ["key", "title", "problem"],
            },
        },
        "assignments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"claim": {"type": "integer"}, "idea": {"type": "string"}},
                "required": ["claim", "idea"],
            },
        },
    },
    "required": ["new_ideas", "assignments"],
}

_EXISTING_REF = re.compile(r"^I(\d+)$")
_DEMAND = sorted(str(k) for k in DEMAND_KINDS)
_NON_DEMAND = sorted(str(k) for k in ClaimKind if k not in DEMAND_KINDS)


@dataclass
class ClusterReport:
    claims_assigned: int = 0
    ideas_created: int = 0
    claims_unassigned: int = 0   # batch failed, malformed, or no existing idea fit
    batches_failed: int = 0
    stopped_by_budget: bool = False


# --- computed idea attributes ---


def payment_status_from_claims(conn: sqlite3.Connection, idea_id: int) -> PaymentStatus:
    """proven: direct or spend evidence; likely: market or cost evidence; else unproven.
    `unproven` means nothing found yet, never that people will not pay."""
    kinds = {
        r["kind"]
        for r in conn.execute(
            "SELECT DISTINCT c.kind FROM idea_claims ic JOIN claims c ON c.id = ic.claim_id"
            " WHERE ic.idea_id = ? AND ic.stance = ?",
            (idea_id, str(Stance.SUPPORTS)),
        )
    }
    if kinds & {str(ClaimKind.WTP_DIRECT), str(ClaimKind.WTP_SPEND)}:
        return PaymentStatus.PROVEN
    if kinds & {str(ClaimKind.WTP_MARKET), str(ClaimKind.WTP_COST)}:
        return PaymentStatus.LIKELY
    return PaymentStatus.UNPROVEN


def buyer_type_from_claims(conn: sqlite3.Connection, idea_id: int) -> str | None:
    """Most common buyer type among supporting claims; None if absent or tied. A label only."""
    counts = Counter(
        r["buyer_type"]
        for r in conn.execute(
            "SELECT c.buyer_type FROM idea_claims ic JOIN claims c ON c.id = ic.claim_id"
            " WHERE ic.idea_id = ? AND ic.stance = ? AND c.buyer_type IS NOT NULL",
            (idea_id, str(Stance.SUPPORTS)),
        )
    )
    top = counts.most_common(2)
    if not top or (len(top) == 2 and top[0][1] == top[1][1]):
        return None
    return top[0][0]


def refresh_idea(conn: sqlite3.Connection, idea_id: int) -> None:
    conn.execute(
        "UPDATE ideas SET payment_status = ?, buyer_type = ? WHERE id = ?",
        (str(payment_status_from_claims(conn, idea_id)), buyer_type_from_claims(conn, idea_id), idea_id),
    )


# --- prompt building ---


def _context_ideas(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT i.id, i.title, i.problem, COUNT(ic.claim_id) AS n FROM ideas i"
        " LEFT JOIN idea_claims ic ON ic.idea_id = i.id GROUP BY i.id"
        " ORDER BY n DESC, i.id LIMIT ?",
        (MAX_CONTEXT_IDEAS,),
    ).fetchall()
    return sorted(rows, key=lambda r: r["id"])


def _batch_prompt(ideas: list[sqlite3.Row], claims: list[sqlite3.Row], allow_new: bool) -> str:
    lines = ["EXISTING IDEAS:"]
    lines += [f"I{r['id']}: {r['title']} - {r['problem'] or ''}" for r in ideas] or ["(none yet)"]
    lines += ["", "NEW IDEAS ARE " + ("ALLOWED." if allow_new else "NOT ALLOWED (use an existing idea or \"none\")."),
              "", "CLAIMS:"]
    for c in claims:
        where = f"{c['community'] or c['source']}: {c['title'] or ''}".strip()
        quote = c["quote"][:MAX_QUOTE_CHARS]
        lines.append(f"claim {c['id']} [{c['kind']}] ({where[:120]}) \"{quote}\"")
    return "\n".join(lines)


# --- the stage ---


def _unassigned(conn: sqlite3.Connection, kinds: list[str]) -> list[sqlite3.Row]:
    marks = ",".join("?" * len(kinds))
    return conn.execute(
        f"SELECT c.id, c.kind, c.quote, i.title, i.community, i.source FROM claims c"
        f" JOIN items i ON i.id = c.item_id"
        f" WHERE c.kind IN ({marks}) AND c.id NOT IN (SELECT claim_id FROM idea_claims)"
        f" ORDER BY c.id",
        kinds,
    ).fetchall()


def _mark_batch(conn: sqlite3.Connection, run_id: int, key: str, status: str, reason: str | None) -> None:
    conn.execute(
        "INSERT INTO work_items (run_id, stage, key, status, reason, updated_at) VALUES (?, 'cluster', ?, ?, ?, ?)"
        " ON CONFLICT (run_id, stage, key) DO UPDATE SET status = excluded.status,"
        " reason = excluded.reason, updated_at = excluded.updated_at",
        (run_id, key, status, reason, utcnow()),
    )
    conn.commit()


def _apply(conn: sqlite3.Connection, run_id: int, data: object, batch: list[sqlite3.Row],
           existing_ids: set[int], allow_new: bool, report: ClusterReport) -> set[int]:
    """Write one batch's assignments. Returns idea ids touched. Bad entries are ignored."""
    if not isinstance(data, dict) or not isinstance(data.get("assignments"), list):
        raise ValueError("response has no 'assignments' list")
    by_id = {c["id"]: c for c in batch}
    defined: dict[str, tuple[str, str]] = {}
    for n in data.get("new_ideas") or []:
        if isinstance(n, dict) and isinstance(n.get("key"), str) and isinstance(n.get("title"), str) \
                and n["title"].strip():
            defined[n["key"]] = (n["title"].strip(), str(n.get("problem") or "").strip())
    created: dict[str, int] = {}
    touched: set[int] = set()
    done: set[int] = set()
    for a in data["assignments"]:
        if not isinstance(a, dict):
            continue
        claim = by_id.get(a.get("claim"))
        ref = a.get("idea")
        if claim is None or claim["id"] in done or not isinstance(ref, str):
            continue
        idea_id: int | None = None
        m = _EXISTING_REF.match(ref)
        if m:
            idea_id = int(m.group(1)) if int(m.group(1)) in existing_ids else None
        elif ref in defined and allow_new and claim["kind"] in {str(k) for k in DEMAND_KINDS}:
            if ref not in created:    # an idea needs at least one demand claim to exist
                title, problem = defined[ref]
                created[ref] = conn.execute(
                    "INSERT INTO ideas (run_id, title, problem) VALUES (?, ?, ?)", (run_id, title, problem)
                ).lastrowid
                report.ideas_created += 1
            idea_id = created[ref]
        if idea_id is None:
            continue
        stance = Stance.CONTRADICTS if claim["kind"] == str(ClaimKind.COUNTER_EVIDENCE) else Stance.SUPPORTS
        conn.execute("INSERT OR IGNORE INTO idea_claims (idea_id, claim_id, stance) VALUES (?, ?, ?)",
                     (idea_id, claim["id"], str(stance)))
        done.add(claim["id"])
        touched.add(idea_id)
        report.claims_assigned += 1
    report.claims_unassigned += len(batch) - len(done)
    return touched


def cluster_claims(
    conn: sqlite3.Connection,
    llm: LLM,
    *,
    run_id: int,
    system_prompt: str,
    model: str,
    batch_size: int = BATCH_SIZE,
) -> ClusterReport:
    report = ClusterReport()
    for kinds, allow_new in ((_DEMAND, True), (_NON_DEMAND, False)):
        pending = _unassigned(conn, kinds)
        for start in range(0, len(pending), batch_size):
            batch = pending[start:start + batch_size]
            key = f"{'demand' if allow_new else 'other'}:{batch[0]['id']}-{batch[-1]['id']}"
            ideas = _context_ideas(conn)
            prompt = _batch_prompt(ideas, batch, allow_new)
            try:
                response = llm.complete_json(stage="cluster", model=model, system=system_prompt,
                                             prompt=prompt, schema=CLUSTER_SCHEMA)
                touched = _apply(conn, run_id, response.data, batch, {r["id"] for r in ideas}, allow_new, report)
            except BudgetExceeded:
                report.stopped_by_budget = True
                conn.rollback()
                return report
            except (LLMError, ValueError) as exc:
                conn.rollback()
                log.warning("cluster batch %s failed: %s", key, exc)
                _mark_batch(conn, run_id, key, "failed", str(exc)[:500])
                report.batches_failed += 1
                report.claims_unassigned += len(batch)
                continue
            for idea_id in touched:
                refresh_idea(conn, idea_id)
            _mark_batch(conn, run_id, key, "done", None)
    return report


# --- manual overrides ---


def merge_ideas(conn: sqlite3.Connection, keep_id: int, drop_id: int) -> None:
    """Merge one idea into another. The merge is recorded on the kept idea and, because
    clustering never re-clusters linked claims, it persists across runs."""
    if keep_id == drop_id:
        raise ValueError("cannot merge an idea into itself")
    keep = conn.execute("SELECT * FROM ideas WHERE id = ?", (keep_id,)).fetchone()
    drop = conn.execute("SELECT * FROM ideas WHERE id = ?", (drop_id,)).fetchone()
    if keep is None or drop is None:
        raise ValueError("unknown idea id")
    conn.execute(
        "INSERT OR IGNORE INTO idea_claims (idea_id, claim_id, stance)"
        " SELECT ?, claim_id, stance FROM idea_claims WHERE idea_id = ?", (keep_id, drop_id))
    override = json.loads(keep["manual_override"] or "{}")
    override.setdefault("merged", []).append({"id": drop_id, "title": drop["title"]})
    conn.execute("UPDATE ideas SET manual_override = ? WHERE id = ?", (json.dumps(override), keep_id))
    conn.execute("DELETE FROM ideas WHERE id = ?", (drop_id,))
    refresh_idea(conn, keep_id)
    conn.commit()
