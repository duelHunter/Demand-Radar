"""The full Markdown report. Reads only the database; contains no model-written prose beyond
idea titles, problem statements and score rationales.

Everything quoted comes from strangers, so it is escaped, and usernames in it are masked.
"""

from __future__ import annotations

import re
import sqlite3
from urllib.parse import quote as url_quote, urlsplit

from ..core.db import utcnow
from ..core.invariants import quote_in_text
from ..core.lens import Rubric
from ..core.models import DEMAND_KINDS, ClaimKind, PaymentStatus
from ..stages.score import ScoredIdea, rank_ideas

MAX_QUOTES_PER_SECTION = 12
TOP_IDEAS = 5

_USERNAME = re.compile(r"(?<![\w/])(/?u/|(?:https?://)?(?:\w+\.)?reddit\.com/u(?:ser)?/)[A-Za-z0-9_-]+", re.IGNORECASE)
_PROFILE = re.compile(r"\bu_[A-Za-z0-9_-]+|/u(?:ser)?/", re.IGNORECASE)   # posts on a user's own profile page
_SPECIAL = re.compile(r"([\\`*_{}\[\]<>|#~&])")
_LABELS = {
    "explicit_demand": "asks for a solution", "implicit_demand": "describes the problem",
    "wtp_direct": "would pay", "wtp_spend": "already pays for a workaround",
    "wtp_market": "paid product exists", "wtp_cost": "cost of the problem",
    "competitor_mention": "existing tool", "counter_evidence": "evidence against",
}
_PAYMENT = {str(k) for k in ClaimKind if str(k).startswith("wtp_")}
_DEMAND_ONLY = {str(k) for k in DEMAND_KINDS} - _PAYMENT


def md(text: str | None) -> str:
    """Untrusted text as one line of inert Markdown, with usernames masked."""
    masked = _USERNAME.sub("[user]", " ".join((text or "").split()))
    return _SPECIAL.sub(r"\\\1", masked)


def link(text: str, url: str | None) -> str:
    try:
        parts = urlsplit(url or "")
        safe = parts.scheme in ("http", "https") and bool(parts.netloc) and not _PROFILE.search(url or "")
    except ValueError:
        safe = False
    return f"[{text}]({url_quote(url, safe=':/?&=%#+,;@~-._')})" if safe else text


def _place(row: sqlite3.Row) -> str:
    community = row["community"]
    if community and community.lower().startswith("u_"):
        community = "user profile"
    return f"{row['source']} / {community}" if community else row["source"]


def _evidence(conn: sqlite3.Connection, idea_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT e.*, ic.stance FROM idea_claims ic JOIN claim_evidence e ON e.claim_id = ic.claim_id"
        " WHERE ic.idea_id = ? ORDER BY e.item_id, e.claim_id", (idea_id,)).fetchall()


def _quote_line(row: sqlite3.Row) -> str:
    notes = [_LABELS[row["kind"]]]
    if row["role"]:
        notes.append(row["role"])
    if row["comment_id"] is None and not quote_in_text(row["quote"], row["item_body"]):
        notes.append("title only")
    if row["promotional"]:
        notes.append("promotional source")
    where = link(md(f"{_place(row)}: {row['title'] or 'untitled'}"), row["url"])
    when = f", {row['created_at'][:10]}" if row["created_at"] else ""
    return f"- \"{md(row['quote'])}\" ({'; '.join(notes)}). {where}{when} `C{row['claim_id']}`"


def _section(title: str, rows: list[sqlite3.Row], empty: str | None = None) -> list[str]:
    if not rows:
        return [f"**{title}.** {empty}", ""] if empty else []
    lines = [f"**{title}**", "", *(_quote_line(r) for r in rows[:MAX_QUOTES_PER_SECTION])]
    if len(rows) > MAX_QUOTES_PER_SECTION:
        lines.append(f"- ...and {len(rows) - MAX_QUOTES_PER_SECTION} more in the database.")
    return [*lines, ""]


def _score_text(s: ScoredIdea) -> str:
    return f"{s.total:g}" + (r"\*" if s.provisional else "")


def _name(criterion: str) -> str:
    return criterion.replace("_", " ").capitalize()


def _idea(conn: sqlite3.Connection, rank: int, s: ScoredIdea) -> list[str]:
    rows = _evidence(conn, s.idea_id)
    honest = [r for r in rows if not r["promotional"]]
    ind = s.independence
    lines = [
        f'<a id="idea-{s.idea_id}"></a>', "", f"### {rank}. {md(s.title)}", "",
        f"**Score {_score_text(s)}** | Validation: {s.validation} | Payment: {s.payment_status}"
        f" | Buyer: {s.buyer_type or 'unclear'} | Idea ID: {s.idea_id}", "",
        f"**Problem.** {md(s.problem) or 'Not described.'}", "",
        f"**Independence.** {ind.independent_discussions} independent discussion(s): {ind.threads} thread(s),"
        f" {ind.authors} known author(s), {ind.sources} source(s).", "",
        *_section("Demand evidence", [r for r in honest if r["kind"] in _DEMAND_ONLY and r["stance"] == "supports"],
                  "None beyond the payment evidence below."),
        *_section("Payment evidence", [r for r in honest if r["kind"] in _PAYMENT and r["stance"] == "supports"],
                  "None found. This means not found yet, not that people will not pay."),
        *_section("Existing tools mentioned", [r for r in rows if r["kind"] == "competitor_mention"]),
        *_section("Evidence against", [r for r in honest if r["stance"] == "contradicts"], "None found."),
        "**Score breakdown**", "", "| Criterion | Value /100 | Weight | Basis |", "|---|---:|---:|---|",
    ]
    for c in s.criteria:
        value = "-" if c.value is None else f"{c.value:g}"
        lines.append(f"| {_name(c.name)} | {value} | {c.weight:g} | {md(c.basis)} |")
    return [*lines, ""]


def _idea_list(ideas: list[ScoredIdea], empty: str) -> list[str]:
    return [f"- [{md(s.title)}](#idea-{s.idea_id}) ({_score_text(s)}, {s.validation})" for s in ideas] or [empty]


def render_report(conn: sqlite3.Connection, rubric: Rubric, *, generated_at: str | None = None) -> str:
    ranked = rank_ideas(conn, rubric)

    def count(sql: str) -> int:
        return conn.execute(sql).fetchone()[0]

    threads, comments = count("SELECT COUNT(*) FROM items"), count("SELECT COUNT(*) FROM comments")
    claims, promo = count("SELECT COUNT(*) FROM claims"), count("SELECT COUNT(*) FROM items WHERE flag IS NOT NULL")
    unfinished = [r["key"] for r in conn.execute(
        "SELECT key FROM work_items WHERE stage = 'pipeline' AND status != 'done'"
        " AND run_id = (SELECT MAX(id) FROM runs) ORDER BY id")]
    labels = [s.validation for s in ranked]
    lines = [
        "# Demand Radar report", "", f"Generated {(generated_at or utcnow())[:16].replace('T', ' ')} UTC.", "",
        "## Contents", "", "1. [Summary](#summary)", "2. [Ranking](#ranking)", "3. [Ideas](#ideas)",
        "4. [Final analysis](#final-analysis)", "5. [Evidence index](#evidence-index)", "",
        '<a id="summary"></a>', "", "## Summary", "",
        f"- {len(ranked)} ideas from {threads} discussions, {comments} comments and {claims} verified quotes.",
        f"- Validation: {labels.count('Strong')} strong, {labels.count('Moderate')} moderate,"
        f" {labels.count('Weak')} weak.",
        "- Payment evidence: " + ", ".join(
            f"{sum(s.payment_status == p for s in ranked)} {p}" for p in PaymentStatus) + ".", "",
        "**How to read this**", "",
        "- Every quote was checked word for word against the stored discussion.",
        "- Validation measures demand only. Weak means fewer than"
        f" {rubric.moderate_from} independent discussions; several comments in one discussion count once.",
        "- \"Unproven\" payment means nothing was found, not that people will not pay. It never lowers a score.",
        "- Scores are judgements from the rubric, not market statistics.",
    ]
    if any(s.provisional for s in ranked):
        lines.append("- **Scores marked \\* are provisional.** Some criteria have not been judged yet, so the score"
                     " covers only the rest. Treat the order as a guide to where demand is, not a final ranking.")
    if promo:
        lines.append(f"- {promo} promotional or bot post(s) were used only to identify existing tools.")
    if unfinished:
        lines.append(f"- **Incomplete run:** the latest run did not finish: {', '.join(unfinished)}."
                     " `demandradar resume` continues it.")

    lines += ["", '<a id="ranking"></a>', "", "## Ranking", ""]
    if ranked:
        lines += ["| # | Idea | Score | Validation | Independent discussions | Payment | Buyer |",
                  "|---:|---|---:|---|---:|---|---|"]
        lines += [f"| {n} | [{md(s.title)}](#idea-{s.idea_id}) | {_score_text(s)}"
                  f" | {s.validation} | {s.independence.independent_discussions} | {s.payment_status}"
                  f" | {s.buyer_type or 'unclear'} |" for n, s in enumerate(ranked, 1)]
    else:
        lines.append("No ideas yet.")

    lines += ["", '<a id="ideas"></a>', "", "## Ideas", ""]
    for n, s in enumerate(ranked, 1):
        lines += _idea(conn, n, s)

    validated = [s for s in ranked if s.validation != "Weak"]
    lines += [
        '<a id="final-analysis"></a>', "", "## Final analysis", "",
        "**Best-supported ideas**", "",
        *_idea_list(validated[:TOP_IDEAS], "- No idea has enough independent discussions yet."), "",
        "**Validated demand with direct payment evidence**", "",
        *_idea_list([s for s in validated if s.payment_status == PaymentStatus.PROVEN], "- None yet."), "",
        "**Validated demand where payment still needs testing**", "",
        *_idea_list([s for s in validated if s.payment_status != PaymentStatus.PROVEN], "- None."), "",
        "**Needs more independent evidence**", "",
        *_idea_list([s for s in ranked if s.validation == "Weak"], "- None."), "",
        '<a id="evidence-index"></a>', "", "## Evidence index", "",
    ]
    index = conn.execute(
        "SELECT i.source, i.community, i.title, i.url, i.flag, COUNT(c.id) AS n FROM items i"
        " JOIN claims c ON c.item_id = i.id GROUP BY i.id ORDER BY i.source, i.community, i.id").fetchall()
    lines += [f"- {link(md(_place(r) + ': ' + (r['title'] or 'untitled')), r['url'])}: {r['n']} quote(s)"
              + (" (promotional)" if r["flag"] else "") for r in index] or ["No evidence yet."]
    return "\n".join(lines).rstrip() + "\n"
