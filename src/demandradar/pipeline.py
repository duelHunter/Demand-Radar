"""Run the stages in order. Each stage reads and writes only the database, so running the
pipeline again for the same run id is how `resume` works."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from .core.config import Config
from .core.db import mark_work
from .core.invariants import independence
from .core.lens import Lens
from .llm.client import LLM
from .llm.prompts import prompt_version
from .render.report import render_report
from .sources.base import Source
from .sources.ingest import MAX_COMMENT_TRIES
from .stages.cluster import ClusterReport, cluster_claims
from .stages.check import CheckReport, check_payment, check_sellers
from .stages.collect import collect, top_up, waiting_for_comments
from .stages.extract import ExtractReport, extract_items
from .stages.focus import focus_of, notes_of, research_idea
from .stages.review import review_ideas
from .stages.validate import assess_ideas, gather_evidence

REPORT_NAME = "demand-radar-report.md"
ONLY_COMMENTS = "only hidden comments are missing"


def write_report(conn: sqlite3.Connection, lens: Lens, output_dir: str | Path) -> Path:
    path = Path(output_dir) / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(conn, lens.rubric), encoding="utf-8")
    return path


def _extract(conn: sqlite3.Connection, llm: LLM, cfg: Config, lens: Lens, run_id: int,
             say: Callable[[str], None]) -> ExtractReport:
    """Extract, with a check of who wrote each post before it and of payment quotes after it."""
    checks = CheckReport()
    say("Checking for posts by sellers...")
    check_sellers(conn, llm, run_id=run_id, lens=lens, model=cfg.models.validate, report=checks)
    say("Extracting quotes...")
    prompt = lens.prompts["extract"]
    e = extract_items(conn, llm, run_id=run_id, system_prompt=prompt, version=prompt_version(prompt),
                      model=cfg.models.extract)
    say(f"  {e.items_done} discussions processed, {e.items_skipped} unchanged, {e.items_failed} failed;"
        f" {e.claims_kept} quotes kept, {e.claims_dropped} rejected."
        + (" Stopped early." if e.stopped_by_budget else ""))
    say("Checking payment quotes...")
    check_payment(conn, llm, run_id=run_id, lens=lens, model=cfg.models.validate, report=checks)
    say(f"  {checks.sellers} posts by sellers set aside, {checks.corrected} payment labels corrected,"
        f" {checks.failed} checks failed.")
    e.items_failed += checks.failed          # keeps the stage open, so Continue tries again
    e.stopped_by_budget = e.stopped_by_budget or checks.stopped_by_budget
    return e


def _cluster(conn: sqlite3.Connection, llm: LLM, cfg: Config, lens: Lens, run_id: int,
             say: Callable[[str], None]) -> ClusterReport:
    say("Grouping into ideas...")
    g = cluster_claims(conn, llm, run_id=run_id, system_prompt=lens.prompts["cluster"], model=cfg.models.cluster)
    say(f"  {g.ideas_created} new ideas, {g.claims_assigned} quotes assigned, {g.batches_failed} batches failed."
        + (" Stopped early." if g.stopped_by_budget else ""))
    return g


def _fine(e: ExtractReport, g: ClusterReport) -> bool:
    return not (e.items_failed or e.stopped_by_budget or g.batches_failed or g.stopped_by_budget)


def run_stages(conn: sqlite3.Connection, llm: LLM, source: Source | None, cfg: Config, lens: Lens,
               run_id: int, say: Callable[[str], None] = print) -> bool:
    """Collect, extract, cluster, validate, review. Without a source, collect and validate are left out.
    Returns True if nothing was left undone.

    Each stage's outcome is stored as a `pipeline` work item, so `resume` and the report know
    what is missing even if the process was killed."""
    stages = [*(["collect"] if source else []), "extract", "cluster", *(["validate"] if source else []), "review"]
    for stage in stages:
        mark_work(conn, run_id, "pipeline", stage, "pending")
    results: list[bool] = []
    work = (conn, llm, cfg, lens, run_id, say)

    def finish(ok: bool, reason: str | None = None) -> None:
        mark_work(conn, run_id, "pipeline", stages[len(results)], "done" if ok else "failed", None if ok else reason)
        results.append(ok)

    if source is not None:
        t = top_up(conn, source, lens)
        if t.gained:
            say(f"Loaded {t.gained} hidden comments in {t.completed} stored discussions.")
        say("Collecting discussions...")
        c = collect(conn, llm, source, run_id=run_id, lens=lens, model=cfg.models.collect, limits=cfg.collect)
        say(f"  {c.searches} searches, {c.threads_read} discussions read, {c.failures} failures."
            f" Stopped: {c.stopped_because}.")
        loop = conn.execute("SELECT status FROM work_items WHERE run_id = ? AND stage = 'collect' AND key = 'loop'",
                            (run_id,)).fetchone()
        waiting = waiting_for_comments(conn, source)
        if waiting:
            say(f"  Hidden comments of {waiting} discussion(s) could not be loaded. Continue tries again,"
                f" {MAX_COMMENT_TRIES} times at most.")
        if t.problem or c.problem:
            say(f"  Reason: {t.problem or c.problem}")
        rest = loop["status"] == "done" and not (c.failures or t.stopped)
        finish(rest and not waiting, ONLY_COMMENTS if rest else None)

    e = _extract(*work)
    finish(not (e.items_failed or e.stopped_by_budget))
    g = _cluster(*work)
    finish(not (g.batches_failed or g.stopped_by_budget))
    ready = all(results[-2:])                    # whether every quote is read and grouped

    if source is not None:
        say("Looking for payment evidence...")
        v = gather_evidence(conn, llm, source, run_id=run_id, lens=lens, model=cfg.models.validate,
                            limits=cfg.validate)
        say(f"  {v.gathered} ideas researched, {v.threads_read} discussions read, {v.failed} failed."
            + (f" Stopped: {v.stopped_because}." if v.stopped_because else ""))
        # With quotes or groups missing, the best ideas to check may not be known yet, so checking
        # stays open for `resume`. Ideas already checked are not checked again.
        ok = ready and not (v.failed or v.stopped_because)
        if v.threads_read or v.waiting:
            # New discussions go through the same quote check and grouping as all other evidence.
            e, g = _extract(*work), _cluster(*work)
            again = _fine(e, g)
            ok, ready = ok and again, again
            if not (e.stopped_by_budget or g.stopped_by_budget):
                assess_ideas(conn, run_id=run_id, model=cfg.models.validate)
        finish(ok and not waiting_for_comments(conn, source), ONLY_COMMENTS if ok else None)

    if ready:
        say("Reviewing ideas...")
        r = review_ideas(conn, llm, run_id=run_id, lens=lens, models=cfg.models, limits=cfg.review, say=say)
        say(f"  {r.reviewed} ideas reviewed, {r.failed} failed."
            + (f" {r.left} more qualify and wait for the next run." if r.left else "")
            + (f" Stopped: {r.stopped_because}." if r.stopped_because else ""))
        finish(not (r.failed or r.stopped_because))
    else:
        finish(False)                            # reviews would be out of date once the rest is read
    return all(results)


def run_focus(conn: sqlite3.Connection, llm: LLM, source: Source | None, cfg: Config, lens: Lens,
              run_id: int, say: Callable[[str], None] = print) -> bool:
    """Research the one idea this run is about: find more discussions, extract, cluster, review it.
    The source is only needed until the discussions are read. Returns True if nothing was left undone."""
    stages = ("focus", "extract", "cluster", "review")
    done = {r["key"] for r in conn.execute(
        "SELECT key FROM work_items WHERE run_id = ? AND stage = 'pipeline' AND status = 'done'", (run_id,))}
    for stage in stages:
        if stage != "focus" or source is not None:
            mark_work(conn, run_id, "pipeline", stage, "pending")

    def finish(stage: str, ok: bool) -> bool:
        mark_work(conn, run_id, "pipeline", stage, "done" if ok else "failed")
        return ok

    idea_id = focus_of(conn, run_id)
    idea = conn.execute("SELECT title FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    if idea is None:                             # merged into another idea since
        say("That idea no longer exists.")
        return all([finish(stage, True) for stage in stages])
    found = "focus" in done
    if source is not None:
        say(f"Looking for more discussions about: {idea['title']}")
        f = research_idea(conn, llm, source, run_id=run_id, lens=lens, model=cfg.models.collect, limits=cfg.focus)
        say(f"  {f.searches} searches, {f.threads_read} new discussions read, {f.failed} failed."
            + (f" Stopped: {f.stopped_because}." if f.stopped_because else ""))
        found = finish("focus", f.ok)
    work = (conn, llm, cfg, lens, run_id, say)
    e = _extract(*work)
    extracted = finish("extract", not (e.items_failed or e.stopped_by_budget))
    g = _cluster(*work)
    grouped = finish("cluster", not (g.batches_failed or g.stopped_by_budget))
    if not (found and extracted and grouped):
        return finish("review", False)           # it would be out of date once the rest is read
    say("Reviewing the idea...")
    r = review_ideas(conn, llm, run_id=run_id, lens=lens, models=cfg.models, limits=cfg.review, only=idea_id)
    if r.failed or r.stopped_because:
        say("  The review failed." + (f" Stopped: {r.stopped_because}." if r.stopped_because else ""))
    ok = finish("review", not (r.failed or r.stopped_because))
    now, before = independence(conn, idea_id).independent_discussions, notes_of(conn, run_id)["before"]
    say(f"{idea['title']}: {now} independent discussion{'' if now == 1 else 's'} now, {before} before."
        + ("" if now > before else " No new independent support was found."))
    return ok
