"""The one-page brief of one idea, written on request.

A model writes the prose. Every statement about the evidence cites quotes it was shown, and a tool may
only be listed if a cited quote names it; an answer that breaks this is redone once and then rejected.
Counts, scores and payment status are not asked for: render/brief.py takes them from the database.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from typing import Any

from ..core.db import utcnow
from ..core.invariants import require_valid_citations
from ..core.lens import Lens
from ..llm.client import LLM
from ..llm.prompts import prompt_version
from ..render.evidence import idea_evidence, idea_review
from .review import ask_checked, build_brief, clean_text
from .score import ScoredIdea

STAGE = "brief"
MAX_CHARS = 420              # about 45 words with room to spare; longer would not fit on a page
MAX_CITED = 4

_TEXT = {"type": "string"}
_CITED = {"type": "object", "properties": {"text": _TEXT, "claims": {"type": "array", "items": {"type": "integer"}}},
          "required": ["text", "claims"]}
SCHEMA = {
    "type": "object",
    "properties": {
        "problem": _CITED, "who": _CITED,
        "competitors": {"type": "array", "items": {
            "type": "object", "properties": {"name": _TEXT, **_CITED["properties"]},
            "required": ["name", "text", "claims"]}},
        "first_version": {"type": "array", "items": _CITED},
        "leave_out": {"type": "array", "items": _TEXT},
        "risk": _CITED,
        "payment_test": {"type": "object", "properties": {"steps": _TEXT, "pass_mark": _TEXT},
                         "required": ["steps", "pass_mark"]},
    },
    "required": ["problem", "who", "competitors", "first_version", "leave_out", "risk", "payment_test"],
}


def _material(conn: sqlite3.Connection, idea: ScoredIdea) -> tuple[str, dict[int, str]]:
    """What the model is shown, and the shown quotes by id."""
    shown = build_brief(conn, idea)
    evidence = idea_evidence(conn, idea.idea_id)
    quotes = {q.claim_id: f"{q.text} {q.where}" for group in (evidence.demand, evidence.payment, evidence.tools,
                                                              evidence.against) for q in group}
    parts = [shown.text]
    for agent, side in (idea_review(conn, idea.idea_id) or {}).items():
        points = [f"- {p.text} ({', '.join(f'C{c}' for c in p.claim_ids if c in shown.claim_ids)})" for p in side.points]
        parts.append("\n".join([f"ARGUMENT {'FOR' if agent == 'advocate' else 'AGAINST'}:", *points,
                                f"In short: {side.verdict}"]))
    return "\n\n".join(parts), {c: quotes[c] for c in shown.claim_ids}


def _version(material: str, lens: Lens) -> str:
    return "b-" + hashlib.sha256(f"{material}\n{prompt_version(lens.prompts['brief'])}".encode("utf-8")).hexdigest()[:16]


def current_version(conn: sqlite3.Connection, idea: ScoredIdea, lens: Lens) -> str:
    return _version(_material(conn, idea)[0], lens)


def read_brief(data: object, quotes: dict[int, str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("the answer is not an object")
    shown = frozenset(quotes)

    def text(value: object, where: str) -> str:
        if isinstance(value, str) and len(value) > MAX_CHARS:
            raise ValueError(f"{where} is too long: {len(value)} characters, at most {MAX_CHARS} allowed")
        return clean_text(value, shown)

    def cited(value: object, where: str) -> dict[str, Any]:
        claims = value.get("claims") if isinstance(value, dict) else None
        if not isinstance(claims, list) or not claims or any(type(c) is not int for c in claims):
            raise ValueError(f"{where} cites no quote")
        if set(claims) - shown:
            raise ValueError(f"{where} cites quotes that were not shown: {sorted(set(claims) - shown)}")
        return {"text": text(value.get("text"), where), "claims": list(dict.fromkeys(claims))[:MAX_CITED]}

    def items(name: str, low: int, high: int) -> list[Any]:
        value = data.get(name)
        if not isinstance(value, list) or len(value) < low:
            raise ValueError(f"{name} needs at least {low} entries")
        return value[:high]

    competitors = []
    for c in items("competitors", 0, 4):
        entry = cited(c, "a competitor")
        name = text(c.get("name"), "a competitor's name")
        said = " ".join(quotes[q] for q in entry["claims"]).lower()
        if not any(word in said for word in re.findall(r"\w{3,}", name.lower()) or [name.lower()]):
            raise ValueError(f"no quote cited for {name!r} names it")
        competitors.append({"name": name, **entry})
    test = data.get("payment_test")
    if not isinstance(test, dict):
        raise ValueError("payment_test is missing")
    return {
        "problem": cited(data.get("problem"), "problem"), "who": cited(data.get("who"), "who"),
        "competitors": competitors,
        "first_version": [cited(f, "a first_version feature") for f in items("first_version", 2, 5)],
        "leave_out": [text(x, "leave_out") for x in items("leave_out", 0, 3)],
        "risk": cited(data.get("risk"), "risk"),
        "payment_test": {k: text(test.get(k), f"payment_test {k}") for k in ("steps", "pass_mark")},
    }


def write_brief(conn: sqlite3.Connection, llm: LLM, idea: ScoredIdea, *, lens: Lens, model: str) -> bool:
    """Write and store the brief. False if the stored one is still up to date. Raises LLMError,
    BudgetExceeded, or ValueError if the answer broke the rules twice; an older brief then stays."""
    material, quotes = _material(conn, idea)
    if not quotes:
        raise ValueError("this idea has no quotes to write from")
    version = _version(material, lens)
    stored = conn.execute("SELECT version FROM briefs WHERE idea_id = ?", (idea.idea_id,)).fetchone()
    if stored and stored["version"] == version:
        return False
    brief = ask_checked(llm, stage=STAGE, model=model, system=lens.prompts["brief"], prompt=f"BRIEF\n\n{material}",
                        schema=SCHEMA, read=lambda d: read_brief(d, quotes))
    parts = [brief["problem"], brief["who"], brief["risk"], *brief["competitors"], *brief["first_version"]]
    require_valid_citations(conn, idea.idea_id, [c for p in parts for c in p["claims"]])
    conn.execute("INSERT OR REPLACE INTO briefs (idea_id, content, version, created_at) VALUES (?, ?, ?, ?)",
                 (idea.idea_id, json.dumps(brief), version, utcnow()))
    conn.commit()
    return True
