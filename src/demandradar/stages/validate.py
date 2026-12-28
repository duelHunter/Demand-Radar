"""Stage 4: run the registered validators on the best-ranked ideas.

`gather_evidence` researches ideas and stores new discussions; after the pipeline has extracted
and grouped them, `assess_ideas` records each result. Between the two an idea's work item is
`pending` with the notes of what was done, so an interrupted run never repeats finished research.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..core.budget import BudgetExceeded
from ..core.config import ValidateConfig
from ..core.db import mark_work, utcnow
from ..core.lens import Lens
from ..llm.client import LLM, LLMError
from ..sources.base import Source, SourceError
from ..validators import VALIDATORS, Research, Validator
from .score import rank_ideas

log = logging.getLogger(__name__)

STAGE = "validate"
MAX_FAILURES_IN_A_ROW = 3


@dataclass
class GatherReport:
    gathered: int = 0
    failed: int = 0
    threads_read: int = 0
    waiting: int = 0             # researched (now or before an interruption) but not assessed yet
    stopped_because: str = ""


def _work(conn: sqlite3.Connection, run_id: int, validator: str) -> dict[int, sqlite3.Row]:
    prefix = f"{validator}:"
    rows = conn.execute("SELECT key, status, reason FROM work_items WHERE run_id = ? AND stage = ? ORDER BY id",
                        (run_id, STAGE)).fetchall()
    return {int(r["key"][len(prefix):]): r for r in rows if r["key"].startswith(prefix)}


def _select(conn: sqlite3.Connection, validator: Validator, work: dict[int, sqlite3.Row], lens: Lens,
            limits: ValidateConfig) -> list[int]:
    """Ideas to research now: this run's failed ones, then the best-ranked eligible ones. Ideas
    already handled count towards the per-run maximum, so resuming does not widen the run."""
    since = (datetime.now(timezone.utc) - timedelta(days=limits.recheck_days)).isoformat(timespec="seconds")
    recent = {r["idea_id"] for r in conn.execute(
        "SELECT idea_id FROM validations WHERE validator = ? AND created_at > ?", (validator.name, since))}
    ranked = rank_ideas(conn, lens.rubric)
    existing = {s.idea_id for s in ranked}
    retry = [i for i, r in work.items() if r["status"] == "failed" and i in existing]
    fresh = [s.idea_id for s in ranked
             if s.idea_id not in work and s.idea_id not in recent and validator.wants(s)
             and s.independence.independent_discussions >= limits.min_discussions]
    return retry + fresh[:max(0, limits.max_ideas - len(work))]


def gather_evidence(conn: sqlite3.Connection, llm: LLM, source: Source, *, run_id: int, lens: Lens, model: str,
                    limits: ValidateConfig) -> GatherReport:
    """Never raises for source, model or budget problems."""
    report = GatherReport()
    research = Research(conn, llm, source, lens, model, limits)
    failures = 0
    before = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    for validator in VALIDATORS.values():
        for idea_id in _select(conn, validator, _work(conn, run_id, validator.name), lens, limits):
            key = f"{validator.name}:{idea_id}"
            try:
                notes = validator.gather(research, idea_id)
            except BudgetExceeded as exc:
                report.stopped_because = str(exc)
                break
            except (SourceError, LLMError, ValueError) as exc:
                log.warning("validate %s failed: %s", key, exc)
                mark_work(conn, run_id, STAGE, key, "failed", str(exc)[:500])
                report.failed += 1
                failures += 1
                if failures >= MAX_FAILURES_IN_A_ROW:
                    report.stopped_because = f"{failures} ideas failed in a row; last: {str(exc)[:200]}"
                    break
                continue
            failures = 0
            mark_work(conn, run_id, STAGE, key, "pending", json.dumps(notes))
            report.gathered += 1
        report.waiting += sum(r["status"] == "pending" for r in _work(conn, run_id, validator.name).values())
        if report.stopped_because:
            break
    # Counted from the database, so discussions read before a failure or budget stop are included.
    report.threads_read = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] - before
    return report


def assess_ideas(conn: sqlite3.Connection, *, run_id: int, model: str) -> int:
    """Store a result for every researched idea of this run. Returns how many."""
    done = 0
    for validator in VALIDATORS.values():
        for idea_id, row in _work(conn, run_id, validator.name).items():
            if row["status"] != "pending":
                continue
            if conn.execute("SELECT 1 FROM ideas WHERE id = ?", (idea_id,)).fetchone():   # else merged away
                result = validator.assess(conn, idea_id, json.loads(row["reason"]))
                conn.execute("INSERT INTO validations (idea_id, validator, result, model, created_at)"
                             " VALUES (?, ?, ?, ?, ?)", (idea_id, validator.name, json.dumps(result), model, utcnow()))
                done += 1
            mark_work(conn, run_id, STAGE, f"{validator.name}:{idea_id}", "done", row["reason"])
    return done
