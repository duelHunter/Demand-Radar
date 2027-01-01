"""The full Markdown report. Reads only the database; contains no model-written prose beyond
idea titles, problem statements and the review panel's arguments and reasons.

Everything quoted comes from strangers, so it is escaped, and usernames in it are masked.
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Sequence

from ..core.db import utcnow
from ..core.lens import Rubric
from ..core.models import PaymentStatus
from ..stages.score import ScoredIdea, rank_ideas
from .evidence import Quote, Side, comment_coverage, idea_evidence, idea_review, mask, payment_search, place, safe_url

MAX_QUOTES_PER_SECTION = 12
TOP_IDEAS = 5

_SPECIAL = re.compile(r"([\\`*_{}\[\]<>|#~&])")


def md(text: str | None) -> str:
    """Untrusted text as one line of inert Markdown, with usernames masked."""
    return _SPECIAL.sub(r"\\\1", mask(text))


def link(text: str, url: str | None) -> str:
    target = safe_url(url)
    return f"[{text}]({target})" if target else text


def _quote_line(q: Quote) -> str:
    when = f", {q.date}" if q.date else ""
    return f"- \"{md(q.text)}\" ({'; '.join(q.notes)}). {link(md(q.where), q.url)}{when} `C{q.claim_id}`"


def _section(title: str, rows: Sequence[Quote], empty: str | None = None,
             cited: frozenset[int] = frozenset()) -> list[str]:
    if not rows:
        return [f"**{title}.** {empty}", ""] if empty else []
    rows = sorted(rows, key=lambda q: q.claim_id not in cited)      # what the arguments cite is always listed first
    lines = [f"**{title}**", "", *(_quote_line(r) for r in rows[:MAX_QUOTES_PER_SECTION])]
    if len(rows) > MAX_QUOTES_PER_SECTION:
        lines.append(f"- ...and {len(rows) - MAX_QUOTES_PER_SECTION} more in the database.")
    return [*lines, ""]


def _argument(title: str, side: Side | None) -> list[str]:
    if side is None:
        return []
    return [f"**{title}.** {md(side.verdict)}", "", *(
        f"- {md(p.text)}" + "".join(f" `C{c}`" for c in p.claim_ids) for p in side.points), ""]


def _score_text(s: ScoredIdea) -> str:
    return f"{s.total:g}" + (r"\*" if s.provisional else "")


def _name(criterion: str) -> str:
    return criterion.replace("_", " ").capitalize().replace("Mvp", "MVP")


def _idea(conn: sqlite3.Connection, rank: int, s: ScoredIdea) -> list[str]:
    evidence = idea_evidence(conn, s.idea_id)
    ind = s.independence
    searched = payment_search(conn, s.idea_id)
    review = idea_review(conn, s.idea_id) or {}
    cited = frozenset(c for side in review.values() for p in side.points for c in p.claim_ids)
    nothing = f"None found after {searched}." if searched else "None found, and not searched for specifically yet."
    lines = [
        f'<a id="idea-{s.idea_id}"></a>', "", f"### {rank}. {md(s.title)}", "",
        f"**Score {_score_text(s)}** | Validation: {s.validation} | Payment: {s.payment_status}"
        f" | Buyer: {s.buyer_type or 'unclear'} | Idea ID: {s.idea_id}", "",
        f"**Problem.** {md(s.problem) or 'Not described.'}", "",
        f"**Independence.** {ind.independent_discussions} independent discussion(s): {ind.threads} thread(s),"
        f" {ind.authors} known author(s), {ind.sources} source(s).", "",
        *_argument("The case for", review.get("advocate")),
        *_argument("The case against", review.get("skeptic")),
        *_section("Demand evidence", evidence.demand,
                  "None beyond the payment evidence below.", cited),
        *_section("Payment evidence", evidence.payment, nothing + " That is not proof that people will not pay.", cited),
        *([f"Checked with {searched}.", ""] if evidence.payment and searched else []),
        *_section("Existing tools mentioned", evidence.tools, None, cited),
        *_section("Evidence against", evidence.against, "None found.", cited),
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

    threads, coverage = count("SELECT COUNT(*) FROM items"), comment_coverage(conn)
    claims, promo = count("SELECT COUNT(*) FROM claims"), count("SELECT COUNT(*) FROM items WHERE flag IS NOT NULL")
    unfinished = [r["key"] for r in conn.execute(
        "SELECT key FROM work_items WHERE stage = 'pipeline' AND status != 'done'"
        " AND run_id = (SELECT MAX(id) FROM runs) ORDER BY id")]
    labels = [s.validation for s in ranked]
    lines = [
        "# Demand Radar report", "", f"Generated {(generated_at or utcnow())[:16].replace('T', ' ')} UTC.", "",
        "## Contents", "", "1. [Summary](#summary)", "2. [Ranking](#ranking)", "3. [Ideas](#ideas)",
        "4. [Final analysis](#final-analysis)", "5. [Evidence index](#evidence-index)",
        "6. [Comments read](#comments-read)", "",
        '<a id="summary"></a>', "", "## Summary", "",
        f"- {len(ranked)} ideas from {threads} discussions, {coverage.read} comments and {claims} verified quotes.",
        f"- Validation: {labels.count('Strong')} strong, {labels.count('Moderate')} moderate,"
        f" {labels.count('Weak')} weak.",
        "- Payment evidence: " + ", ".join(
            f"{sum(s.payment_status == p for s in ranked)} {p}" for p in PaymentStatus)
        + f". Searched for specifically on {sum(payment_search(conn, s.idea_id) is not None for s in ranked)}"
        f" of {len(ranked)} ideas.",
        f"- Review panel: {sum(not s.provisional for s in ranked)} of {len(ranked)} ideas reviewed.", "",
        "**How to read this**", "",
        "- Every quote was checked word for word against the stored discussion.",
        "- Validation measures demand only. Weak means fewer than"
        f" {rubric.moderate_from} independent discussions; several comments in one discussion count once.",
        "- \"Proven\" payment means at least two different people say they pay or would pay. \"Likely\" is anything less,"
        " such as one person, the price of a rival product, or hours lost.",
        "- \"Unproven\" payment means nothing was found, not that people will not pay. It never lowers a score.",
        "- Scores are judgements from the rubric, not market statistics.",
    ]
    if any(s.provisional for s in ranked):
        lines.append("- **Scores marked \\* are provisional.** The review panel has not judged them yet, so the score"
                     " covers only demand and payment. They are listed after the reviewed ideas and cannot be compared"
                     " with them.")
    if any(not s.provisional for s in ranked):
        lines.append("- **The case for and against** each reviewed idea was written by Claude, and every point names the"
                     " quotes it rests on, such as `C12`. Claude also scored the criteria that cannot be computed.")
    if promo:
        lines.append(f"- {promo} promotional or bot post(s) were used only to identify existing tools.")
    if coverage.partly:
        lines.append(f"- **Read {coverage.read} of {coverage.total} comments.** {len(coverage.partly)} discussion(s)"
                     " are incomplete; see [Comments read](#comments-read).")
    if unfinished:
        lines.append(f"- **Incomplete run:** the latest run did not finish: {', '.join(unfinished)}."
                     " Use Continue in Demand Radar to finish it.")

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
    lines += [f"- {link(md(place(r) + ': ' + (r['title'] or 'untitled')), r['url'])}: {r['n']} quote(s)"
              + (" (promotional)" if r["flag"] else "") for r in index] or ["No evidence yet."]
    lines += ["", '<a id="comments-read"></a>', "", "## Comments read", ""]
    if coverage.partly:
        lines += ["The totals are the source's own counts. They include comments that were deleted, removed or"
                  " filtered, which nobody can read any more.", ""]
        lines += [f"- {link(md(p.where + ': ' + p.title), p.url)}: read {p.read} of {p.total} comments"
                  + (f" (at least {p.hidden} hidden could not be loaded)" if p.hidden else "") for p in coverage.partly]
    else:
        lines.append("Every comment was read." if coverage.read else "No comments yet.")
    return "\n".join(lines).rstrip() + "\n"
