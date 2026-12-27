"""Run the stages in order. Each stage reads and writes only the database, so running the
pipeline again for the same run id is how `resume` works."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

from .core.config import Config
from .core.db import mark_work
from .core.lens import Lens
from .llm.client import LLM
from .llm.prompts import prompt_version
from .render.report import render_report
from .sources.base import Source
from .stages.cluster import cluster_claims
from .stages.collect import collect
from .stages.extract import extract_items

REPORT_NAME = "demand-radar-report.md"


def write_report(conn: sqlite3.Connection, lens: Lens, output_dir: str | Path) -> Path:
    path = Path(output_dir) / REPORT_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_report(conn, lens.rubric), encoding="utf-8")
    return path


def run_stages(conn: sqlite3.Connection, llm: LLM, source: Source | None, cfg: Config, lens: Lens,
               run_id: int, say: Callable[[str], None] = print) -> bool:
    """Collect (if a source is given), extract, cluster. Returns True if nothing was left undone.

    Each stage's outcome is stored as a `pipeline` work item, so `resume` and the report know
    what is missing even if the process was killed."""
    stages = (["collect"] if source is not None else []) + ["extract", "cluster"]
    for stage in stages:
        mark_work(conn, run_id, "pipeline", stage, "pending")
    results: list[bool] = []

    def finish(ok: bool) -> None:
        mark_work(conn, run_id, "pipeline", stages[len(results)], "done" if ok else "failed")
        results.append(ok)

    if source is not None:
        say("Collecting discussions...")
        c = collect(conn, llm, source, run_id=run_id, lens=lens, model=cfg.models.collect, limits=cfg.collect)
        say(f"  {c.searches} searches, {c.threads_read} discussions read, {c.failures} failures."
            f" Stopped: {c.stopped_because}.")
        loop = conn.execute("SELECT status FROM work_items WHERE run_id = ? AND stage = 'collect' AND key = 'loop'",
                            (run_id,)).fetchone()
        finish(loop["status"] == "done" and not c.failures)

    say("Extracting quotes...")
    prompt = lens.prompts["extract"]
    e = extract_items(conn, llm, run_id=run_id, system_prompt=prompt, version=prompt_version(prompt),
                      model=cfg.models.extract)
    say(f"  {e.items_done} discussions processed, {e.items_skipped} unchanged, {e.items_failed} failed;"
        f" {e.claims_kept} quotes kept, {e.claims_dropped} rejected."
        + (" Stopped by the budget." if e.stopped_by_budget else ""))
    finish(not (e.items_failed or e.stopped_by_budget))

    say("Grouping into ideas...")
    g = cluster_claims(conn, llm, run_id=run_id, system_prompt=lens.prompts["cluster"], model=cfg.models.cluster)
    say(f"  {g.ideas_created} new ideas, {g.claims_assigned} quotes assigned, {g.batches_failed} batches failed."
        + (" Stopped by the budget." if g.stopped_by_budget else ""))
    finish(not (g.batches_failed or g.stopped_by_budget))
    return all(results)
