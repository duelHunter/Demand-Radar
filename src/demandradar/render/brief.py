"""One idea's brief as Markdown for a one-page PDF. The numbers come from the database; the prose was
written by a model and checked in stages/brief.py."""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..stages.score import ScoredIdea
from .evidence import Quote, idea_evidence, mask, payment_search
from .report import link, md

QUOTES = 3
MAX_QUOTE_CHARS = 180
MAX_TITLE_CHARS = 115


def idea_brief(conn: sqlite3.Connection, idea_id: int) -> dict[str, Any] | None:
    """The stored brief with usernames masked, or None. Quotes removed since are no longer cited."""
    row = conn.execute("SELECT content, version, created_at FROM briefs WHERE idea_id = ?", (idea_id,)).fetchone()
    if row is None:
        return None
    linked = {r["claim_id"] for r in conn.execute("SELECT claim_id FROM idea_claims WHERE idea_id = ?", (idea_id,))}

    def clean(value: Any) -> Any:
        if isinstance(value, str):
            return mask(value)
        if isinstance(value, list):
            return [clean(v) for v in value]
        return {k: [c for c in v if c in linked] if k == "claims" else clean(v) for k, v in value.items()}

    return {**clean(json.loads(row["content"])), "version": row["version"], "created": row["created_at"][:10]}


def _short(text: str, limit: int = MAX_QUOTE_CHARS) -> str:
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0] + "..."


def render_brief(conn: sqlite3.Connection, idea: ScoredIdea, rank: int, brief: dict[str, Any]) -> str:
    evidence, ind = idea_evidence(conn, idea.idea_id), idea.independence
    quotes = {q.claim_id: q for group in (evidence.demand, evidence.payment, evidence.tools, evidence.against)
              for q in group}
    sources: dict[str, tuple[int, Quote]] = {}       # discussions in the order they are cited

    def cite(claims: list[int]) -> str:
        numbers = {}
        for q in (quotes[c] for c in claims if c in quotes):
            n, first = sources.setdefault(q.url or q.where, (len(sources) + 1, q))
            numbers[n] = link(str(n), first.url)
        return f" ({', '.join(numbers[n] for n in sorted(numbers))})" if numbers else ""

    def said(part: dict[str, Any]) -> str:
        return md(part["text"]) + cite(part["claims"])

    value = {c.name: c.value for c in idea.criteria}

    def score(name: str) -> str:
        return "not judged" if value.get(name) is None else f"{value[name]:g}"

    searched = payment_search(conn, idea.idea_id)
    lines = [
        f"# {md(idea.title)}", "",
        f"Brief of {brief['created']}. Written by Claude. This idea has {len(quotes)} quotes. Numbers in brackets are"
        " the discussions listed at the end.", "",
        "| Rank | Score | Independent discussions | Demand | Payment evidence | Suits an extension | Competition (high = little) |",
        "|---:|---:|---:|---|---|---:|---:|",
        f"| {rank} | {idea.total:g}{' (provisional)' if idea.provisional else ''} | {ind.independent_discussions}"
        f" | {idea.validation} | {idea.payment_status} | {score('extension_suitability')} | {score('competition')} |", "",
        "## Problem", "", said(brief["problem"]), "",
        "## Who has it", "", said(brief["who"]), "",
        "## What people said", "",
    ]
    # The best payment quote, then what the problem rests on. One per discussion.
    pay = sorted(evidence.payment, key=lambda q: q.notes[0] != "would pay")
    wanted = [*pay[:1], *(quotes[c] for c in brief["problem"]["claims"] + brief["who"]["claims"] if c in quotes),
              *evidence.demand, *pay]
    chosen: dict[str, Quote] = {}
    for q in wanted:
        chosen.setdefault(q.url or q.where, q)
    lines += [f"- \"{md(_short(q.text))}\" ({q.notes[0]}){cite([q.claim_id])}" for q in list(chosen.values())[:QUOTES]]
    if not evidence.payment:
        lines.append(f"- Payment: nothing found{f' after {searched}' if searched else ', and not searched for yet'}."
                     " That is not proof that people will not pay.")
    lines += ["", "## Existing tools", ""]
    lines += [f"- **{md(c['name'])}:** {said(c)}" for c in brief["competitors"]] or ["No tool was named in the quotes."]
    lines += ["", "## First version", "", *(f"{n}. {said(f)}" for n, f in enumerate(brief["first_version"], 1))]
    if brief["leave_out"]:
        lines += ["", "**Leave out at first:** " + "; ".join(md(x.rstrip(".")) for x in brief["leave_out"]) + "."]
    lines += [
        "", "## Biggest risk", "", said(brief["risk"]), "",
        "## Test whether people will pay", "", md(brief["payment_test"]["steps"]), "",
        f"**Build it if:** {md(brief['payment_test']['pass_mark'])} This is Claude's suggestion, not a fact.", "",
        "## Discussions", "",
        *(f"{n}. {link(md(_short(q.where, MAX_TITLE_CHARS)), q.url)}" for n, q in sources.values()),
    ]
    return "\n".join(lines).rstrip() + "\n"
