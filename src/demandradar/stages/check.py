"""Second look at two judgements that decide the ranking: who wrote a post, and whether a payment
quote really shows payment.

Both work on stored data and are remembered per post or quote and prompt version, so discussions
read by earlier versions are corrected once, without reading them again.
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from dataclasses import dataclass
from typing import Any, Callable

from ..core.budget import BudgetExceeded
from ..core.db import mark_work
from ..core.lens import PAYMENT_KINDS, Lens
from ..core.models import ClaimKind, ItemFlag
from ..llm.client import LLM, LLMError
from ..llm.prompts import prompt_version
from .cluster import refresh_idea

log = logging.getLogger(__name__)

STAGE = "check"
POSTS_PER_CALL = 20
QUOTES_PER_CALL = 30
POST_START, POST_END = 1_200, 600      # disclosures are usually in the first or last lines
AROUND_QUOTE = 300                     # characters shown on each side of a quote
NONE = "none"
LABELS = (*(str(k) for k in PAYMENT_KINDS), str(ClaimKind.IMPLICIT_DEMAND), str(ClaimKind.COMPETITOR_MENTION), NONE)


def _schema(field: str, kind: dict[str, Any]) -> dict[str, Any]:
    entry = {"type": "object", "properties": {"id": {"type": "integer"}, field: kind}, "required": ["id", field]}
    return {"type": "object", "properties": {"answers": {"type": "array", "items": entry}}, "required": ["answers"]}


SELLER_SCHEMA = _schema("seller", {"type": "boolean"})
PAYMENT_SCHEMA = _schema("label", {"type": "string", "enum": list(LABELS)})


@dataclass
class CheckReport:
    sellers: int = 0             # posts newly marked as written by a seller
    corrected: int = 0           # payment quotes given another label or removed
    failed: int = 0
    stopped_by_budget: bool = False


@dataclass(frozen=True)
class _Unit:
    id: int
    key: str
    text: str


def _unit(kind: str, id_: int, text: str, version: str) -> _Unit:
    return _Unit(id_, f"{kind}:{id_}:{hashlib.sha256(text.encode('utf-8')).hexdigest()[:16]}:{version}", text)


def _ask(conn: sqlite3.Connection, llm: LLM, units: list[_Unit], *, run_id: int, model: str, system: str,
         heading: str, field: str, schema: dict[str, Any], size: int, valid: Callable[[Any], bool],
         apply: Callable[[int, Any], str], report: CheckReport) -> None:
    done = {r["key"] for r in conn.execute("SELECT key FROM work_items WHERE stage = ? AND status = 'done'", (STAGE,))}
    units = [u for u in units if u.key not in done]
    for start in range(0, len(units), size):
        batch = units[start:start + size]
        try:
            data = llm.complete_json(stage=STAGE, model=model, system=system, schema=schema,
                                     prompt=f"{heading}\n\n" + "\n\n".join(u.text for u in batch)).data
            if not isinstance(data, dict) or not isinstance(data.get("answers"), list):
                raise ValueError("response has no 'answers' list")
            answers = {a["id"]: a[field] for a in data["answers"]
                       if isinstance(a, dict) and type(a.get("id")) is int and valid(a.get(field))}
            problem = "no usable answer for this one"
        except BudgetExceeded:
            report.stopped_by_budget = True
            return
        except (LLMError, ValueError) as exc:
            log.warning("check failed: %s", exc)
            answers, problem = {}, str(exc)[:500]
        for u in batch:
            if u.id in answers:
                mark_work(conn, run_id, STAGE, u.key, "done", apply(u.id, answers[u.id]))
            else:
                mark_work(conn, run_id, STAGE, u.key, "failed", problem)
                report.failed += 1


def check_sellers(conn: sqlite3.Connection, llm: LLM, *, run_id: int, lens: Lens, model: str,
                  report: CheckReport) -> None:
    """Mark posts whose author makes or sells a product. Everything in such a discussion then only
    counts as competitor evidence, like posts the ignore rules catch."""
    system = lens.prompts["sellers"]
    units = []
    for r in conn.execute("SELECT id, title, body FROM items WHERE flag IS NULL ORDER BY id"):
        body = r["body"].strip()
        if len(body) > POST_START + POST_END:
            body = f"{body[:POST_START]}\n(...)\n{body[-POST_END:]}"
        units.append(_unit("seller", r["id"], f"[P{r['id']}] {r['title'] or ''}\n{body}", prompt_version(system)))

    def apply(item_id: int, seller: bool) -> str:
        if not seller:
            return "not a seller"
        conn.execute("UPDATE items SET flag = ? WHERE id = ? AND flag IS NULL", (str(ItemFlag.VENDOR), item_id))
        for r in conn.execute("SELECT DISTINCT ic.idea_id FROM idea_claims ic JOIN claims c ON c.id = ic.claim_id"
                              " WHERE c.item_id = ?", (item_id,)).fetchall():
            refresh_idea(conn, r["idea_id"])
        report.sellers += 1
        return "seller"

    _ask(conn, llm, units, run_id=run_id, model=model, system=system, heading="POSTS", field="seller",
         schema=SELLER_SCHEMA, size=POSTS_PER_CALL, valid=lambda v: isinstance(v, bool), apply=apply, report=report)


def _around(text: str, quote: str) -> str:
    at = text.find(quote)
    if at < 0:                   # differs in spacing only
        return text[:2 * AROUND_QUOTE + len(quote)]
    return text[max(0, at - AROUND_QUOTE):at + len(quote) + AROUND_QUOTE]


def check_payment(conn: sqlite3.Connection, llm: LLM, *, run_id: int, lens: Lens, model: str,
                  report: CheckReport) -> None:
    """Correct the label of payment quotes. One that is no evidence at all is removed; the work item
    keeps its text and old label."""
    system = lens.prompts["payment"]
    marks = ",".join("?" * len(PAYMENT_KINDS))
    rows = {r["claim_id"]: r for r in conn.execute(
        "SELECT e.claim_id, e.kind, e.quote, e.title, COALESCE(cm.body, e.item_body) AS text FROM claim_evidence e"
        f" LEFT JOIN comments cm ON cm.id = e.comment_id WHERE e.kind IN ({marks}) AND e.promotional = 0"
        " ORDER BY e.claim_id", tuple(str(k) for k in PAYMENT_KINDS))}
    units = [_unit("payment", id_, f"[Q{id_}] Discussion: {r['title'] or ''}\nQuote: \"{r['quote']}\"\n"
                   f"Text around it: {_around(r['text'], r['quote'])}", prompt_version(system))
             for id_, r in rows.items()]

    def apply(claim_id: int, label: str) -> str:
        old = rows[claim_id]["kind"]
        if label == old:
            return f"{old} confirmed"
        ideas = [r["idea_id"] for r in conn.execute("SELECT idea_id FROM idea_claims WHERE claim_id = ?", (claim_id,))]
        if label == NONE:
            conn.execute("DELETE FROM claims WHERE id = ?", (claim_id,))
        else:
            conn.execute("UPDATE claims SET kind = ? WHERE id = ?", (label, claim_id))
        for idea_id in ideas:
            refresh_idea(conn, idea_id)
        report.corrected += 1
        return f"{old} -> {label}: {rows[claim_id]['quote'][:300]}"

    _ask(conn, llm, units, run_id=run_id, model=model, system=system, heading="QUOTES", field="label",
         schema=PAYMENT_SCHEMA, size=QUOTES_PER_CALL, valid=lambda v: v in LABELS, apply=apply, report=report)
