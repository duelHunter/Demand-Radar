"""Research one idea the user chose: search for more discussions about its problem and store them.

What was searched and which discussions were chosen is saved before any is read, so an interrupted
run continues with the same discussions instead of choosing, and paying for, new ones.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import zip_longest
from typing import Any

from ..core.budget import BudgetExceeded
from ..core.config import FocusConfig
from ..core.db import mark_work
from ..core.invariants import independence
from ..core.lens import Lens
from ..llm.client import LLM, LLMError
from ..render.evidence import idea_evidence
from ..sources.base import ItemData, Source, SourceError
from ..sources.flagging import flag_item
from ..sources.ingest import save_thread
from .cluster import merged_ideas
from .collect import QUERIES_SCHEMA, candidate_line, clean_queries

log = logging.getLogger(__name__)

STAGE = "focus"
SEARCH_LIMIT = 25
MAX_CANDIDATES = 60
MAX_QUOTES = 15
MAX_QUOTE_CHARS = 200
MAX_FAILURES_IN_A_ROW = 3

SEARCH_SCHEMA = {"type": "object", "properties": {"queries": QUERIES_SCHEMA}, "required": ["queries"]}
CHOOSE_SCHEMA = {"type": "object", "properties": {"read": {"type": "array", "items": {"type": "string"}}},
                 "required": ["read"]}


@dataclass
class FocusReport:
    searches: int = 0
    threads_read: int = 0
    failed: int = 0
    stopped_because: str = ""

    @property
    def ok(self) -> bool:
        return not (self.failed or self.stopped_because)


def focus_of(conn: sqlite3.Connection, run_id: int) -> int | None:
    """The idea a run is about, or None for an ordinary run."""
    row = conn.execute("SELECT key FROM work_items WHERE run_id = ? AND stage = ?", (run_id, STAGE)).fetchone()
    return int(row["key"]) if row else None


def begin(conn: sqlite3.Connection, run_id: int, idea_id: int) -> None:
    """Record what the run is about and where the idea stood before it."""
    found = independence(conn, idea_id).independent_discussions
    mark_work(conn, run_id, STAGE, str(idea_id), "pending", json.dumps({"before": found}))


def notes_of(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    row = conn.execute("SELECT reason FROM work_items WHERE run_id = ? AND stage = ?", (run_id, STAGE)).fetchone()
    return json.loads(row["reason"])


def _already_searched(conn: sqlite3.Connection, idea_id: int) -> list[dict[str, str]]:
    rows = [r["reason"] for i in [idea_id, *(m["id"] for m in merged_ideas(conn, idea_id))] for r in conn.execute(
        "SELECT reason FROM work_items WHERE stage = ? AND key = ?", (STAGE, str(i)))]
    rows += [r["result"] for r in conn.execute("SELECT result FROM validations WHERE idea_id = ?", (idea_id,))]
    return [s for r in rows for s in json.loads(r).get("searches", [])]


def _about(conn: sqlite3.Connection, idea_id: int, searched: list[dict[str, str]]) -> str:
    idea = conn.execute("SELECT title, problem FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    evidence = idea_evidence(conn, idea_id)

    def quotes(rows: tuple) -> list[str]:
        return [f'- "{q.text[:MAX_QUOTE_CHARS]}"' for q in rows[:MAX_QUOTES]] or ["(none)"]

    return "\n".join([
        f"IDEA: {idea['title']}", f"PROBLEM: {idea['problem'] or ''}",
        "", "WHAT PEOPLE SAID:", *quotes(evidence.demand), "", "EXISTING TOOLS MENTIONED:", *quotes(evidence.tools),
        "", "ALREADY SEARCHED:",
        *([f"- {s['query']}" + (f" (r/{s['community']})" if s["community"] else "") for s in searched] or ["(nothing)"]),
    ])


def _list(data: object, field: str) -> list:
    if not isinstance(data, dict) or not isinstance(data.get(field), list):
        raise ValueError(f"response has no {field!r} list")
    return data[field]


def _plan(conn: sqlite3.Connection, llm: LLM, source: Source, idea_id: int, lens: Lens, model: str,
          limits: FocusConfig) -> dict[str, Any]:
    """Search and choose. Raises if it could not be done properly: "nothing found" must be true."""
    searched = _already_searched(conn, idea_id)
    about = _about(conn, idea_id, searched)

    def ask(task: str, schema: dict[str, Any]) -> object:
        return llm.complete_json(stage=STAGE, model=model, system=lens.prompts["research"],
                                 prompt=f"{about}\n\n{task}", schema=schema).data

    before = {(s["community"].lower(), s["query"].lower()) for s in searched}
    raw = _list(ask(f"TASK: SEARCH\nReturn up to {limits.queries} queries.", SEARCH_SCHEMA), "queries")
    queries = clean_queries(raw, before)[:limits.queries]
    if not queries:
        raise ValueError("no usable queries were proposed")

    known = {r["external_id"] for r in conn.execute("SELECT external_id FROM items WHERE source = ?", (source.name,))}
    oldest = (datetime.now(timezone.utc) - timedelta(days=limits.max_age_days)).isoformat(timespec="seconds")
    searches, results = [], []
    for query, community in queries:
        found = source.search(query, scope=community or None, window="all", limit=SEARCH_LIMIT).items
        searches.append({"query": query, "community": community, "found": len(found)})
        results.append([i for i in found if i.created_at is None or i.created_at >= oldest])
    # Best hits of every search first, so that the first searches do not fill the list.
    candidates: dict[str, ItemData] = {}
    for item in (i for turn in zip_longest(*results) for i in turn if i is not None):
        if item.external_id not in known and len(candidates) < MAX_CANDIDATES:
            known.add(item.external_id)
            candidates[f"T{len(candidates) + 1}"] = item

    chosen: list[str] = []
    if candidates:
        lines = [candidate_line(label, item, lens.ignore) for label, item in candidates.items()]
        answer = ask(f"TASK: CHOOSE\nReturn up to {limits.reads} labels.\n\nCANDIDATES:\n" + "\n".join(lines),
                     CHOOSE_SCHEMA)
        labels = [x for x in _list(answer, "read") if isinstance(x, str) and x in candidates]
        chosen = [candidates[x].external_id for x in dict.fromkeys(labels)][:limits.reads]
    return {"searches": searches, "chosen": chosen}


def research_idea(conn: sqlite3.Connection, llm: LLM, source: Source, *, run_id: int, lens: Lens, model: str,
                  limits: FocusConfig) -> FocusReport:
    """Find and store more discussions about the run's idea. Never raises for source, model or budget
    problems."""
    report = FocusReport()
    idea_id = focus_of(conn, run_id)
    notes = notes_of(conn, run_id)

    def end(status: str) -> FocusReport:
        mark_work(conn, run_id, STAGE, str(idea_id), status, json.dumps(notes))
        return report

    try:
        if "chosen" not in notes:
            notes |= _plan(conn, llm, source, idea_id, lens, model, limits)
            report.searches = len(notes["searches"])
            end("pending")
        failures = 0
        for ref in list(notes["chosen"]):
            if conn.execute("SELECT 1 FROM items WHERE source = ? AND external_id = ?", (source.name, ref)).fetchone():
                continue
            try:
                thread = source.fetch_thread(ref)
            except SourceError as exc:
                log.warning("reading %s failed: %s", ref, exc)
                report.failed += 1
                failures += 1
                if failures >= MAX_FAILURES_IN_A_ROW:
                    report.stopped_because = f"{failures} discussions failed in a row; last: {str(exc)[:200]}"
                    break
                continue
            failures = 0
            flag_item(conn, save_thread(conn, thread), lens.ignore)
            report.threads_read += 1
    except BudgetExceeded as exc:
        report.stopped_because = str(exc)
    except (SourceError, LLMError, ValueError) as exc:
        report.stopped_because = str(exc)[:300]
    if report.failed and not report.stopped_because:
        # A deleted discussion can never be read, so each is tried on one Continue and then given up.
        notes["tries"] = notes.get("tries", 0) + 1
        if notes["tries"] >= 2:
            report.failed = 0
    return end("done" if report.ok else "failed")
