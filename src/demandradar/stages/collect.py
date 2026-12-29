"""Stage 1: find and store discussions.

A bounded loop. Each round the model sees what earlier searches yielded and which discussions
are unread, and answers with searches to run and discussions to read. It has no tools: code runs
the searches, checks every choice, enforces the limits and stops when searching stops paying off.

Every search and read is a work item, so an interrupted run can be resumed: finished searches are
replayed (normally from the cache) to rebuild the candidates, failed work is tried again, and the
loop continues if it had not finished.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass

from ..core.budget import BudgetExceeded
from ..core.config import CollectConfig
from ..core.db import mark_work
from ..core.lens import IgnoreRules, Lens
from ..llm.client import LLM, LLMError
from ..sources.base import ItemData, Source, SourceError
from ..sources.flagging import classify, flag_item
from ..sources.ingest import note_failed_comments, save_thread

log = logging.getLogger(__name__)

STAGE = "collect"
LOOP_KEY = "loop"
MAX_CANDIDATES_SHOWN = 60
MAX_EXCERPT_CHARS = 200
MAX_QUERY_CHARS = 200
MAX_FAILURES_IN_A_ROW = 3     # the source is probably down or refusing; calls may cost money

_COMMUNITY = re.compile(r"^[A-Za-z0-9_]{2,40}$")

QUERIES_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {"query": {"type": "string"}, "community": {"type": "string"}},
        "required": ["query", "community"],
    },
}
COLLECT_SCHEMA = {
    "type": "object",
    "properties": {
        "queries": QUERIES_SCHEMA,
        "read": {"type": "array", "items": {"type": "string"}},
        "stop": {"type": "boolean"},
    },
    "required": ["queries", "read", "stop"],
}


def clean_queries(raw: list, already: set[tuple[str, str]] = frozenset()) -> list[tuple[str, str]]:
    """The valid, not yet seen (query, community) pairs of a model answer. `already` holds
    lower-case (community, query) pairs."""
    out: list[tuple[str, str]] = []
    seen = set(already)
    for q in raw:
        if not isinstance(q, dict) or not isinstance(q.get("query"), str):
            continue
        query = " ".join(q["query"].split())[:MAX_QUERY_CHARS]
        community = re.sub(r"^/?r/", "", str(q.get("community") or "").strip())
        if not query or (community and not _COMMUNITY.match(community)):
            continue
        if (community.lower(), query.lower()) not in seen:
            seen.add((community.lower(), query.lower()))
            out.append((query, community))
    return out


def candidate_line(label: str, item: ItemData, rules: IgnoreRules) -> str:
    """One unread discussion as the model sees it."""
    promo = " (promo)" if classify(rules, title=item.title, text=item.body, author_hash=None) else ""
    excerpt = " ".join(item.body.split())[:MAX_EXCERPT_CHARS]
    comments = "?" if item.engagement is None else item.engagement
    return (f"{label}{promo} [{item.community or item.source}, {comments} comments]"
            f" {' '.join((item.title or '').split())[:200]}" + (f" - {excerpt}" if excerpt else ""))


@dataclass
class CollectReport:
    searches: int = 0
    threads_read: int = 0
    failures: int = 0
    stopped_because: str = ""
    problem: str = ""            # why hidden comments could not be loaded
    stopped_by_budget: bool = False


class _SourceDown(RuntimeError):
    pass


class _Collector:
    def __init__(self, conn: sqlite3.Connection, source: Source, run_id: int, lens: Lens, limits: CollectConfig):
        self.conn, self.source, self.run_id, self.lens, self.limits = conn, source, run_id, lens, limits
        self.report = CollectReport()
        self.known = {r["external_id"] for r in
                      conn.execute("SELECT external_id FROM items WHERE source = ?", (source.name,))}
        self.labels: dict[str, ItemData] = {}         # T1, T2, ... in order of discovery
        self.unread: dict[str, str] = {}              # external id -> label
        self.searched: set[tuple[str, str]] = set()
        self.history: list[str] = []
        self.failures_in_a_row = 0
        self.finished = False
        self.reads_done = conn.execute(
            "SELECT COUNT(*) FROM work_items WHERE run_id = ? AND stage = ? AND status = 'done'"
            " AND key LIKE '[\"read\"%'", (run_id, STAGE)).fetchone()[0]

    @property
    def reads_left(self) -> int:
        return max(0, self.limits.max_threads - self.reads_done)

    def _failed(self, key: str, exc: Exception) -> None:
        log.warning("collect %s failed: %s", key, exc)
        mark_work(self.conn, self.run_id, STAGE, key, "failed", str(exc)[:500])
        self.report.failures += 1
        self.failures_in_a_row += 1
        if self.failures_in_a_row >= MAX_FAILURES_IN_A_ROW:
            raise _SourceDown(f"{self.failures_in_a_row} source calls failed in a row; last: {exc}")

    def search(self, query: str, community: str, outcome: str | None = None) -> int:
        """Run one search and return how many new discussions it found. `outcome` is the recorded
        result when replaying a finished search on resume."""
        self.searched.add((community.lower(), query.lower()))
        key = json.dumps(["search", community, query])
        where = community or "everywhere"
        try:
            result = self.source.search(query, scope=community or None, limit=self.limits.search_limit)
        except SourceError as exc:
            if outcome is None:
                self.history.append(f'{where}: "{query}" -> failed')
                self._failed(key, exc)
            return 0
        self.failures_in_a_row = 0
        new = 0
        for item in result.items:
            if item.external_id in self.known:
                continue
            self.known.add(item.external_id)
            label = f"T{len(self.labels) + 1}"
            self.labels[label] = item
            self.unread[item.external_id] = label
            new += 1
        if outcome is None:
            outcome = f"found {len(result.items)}, new {new}"
            mark_work(self.conn, self.run_id, STAGE, key, "done", outcome)
            self.report.searches += 1
        self.history.append(f'{where}: "{query}" -> {outcome}')
        return new

    def read(self, ref: str) -> None:
        self.unread.pop(ref, None)
        key = json.dumps(["read", ref])
        try:
            thread = self.source.fetch_thread(ref)
        except SourceError as exc:
            self._failed(key, exc)
            return
        self.failures_in_a_row = 0
        self.report.problem = thread.problem or self.report.problem
        flag_item(self.conn, save_thread(self.conn, thread), self.lens.ignore)
        mark_work(self.conn, self.run_id, STAGE, key, "done", f"comments {len(thread.comments)}, hidden {thread.hidden}")
        self.reads_done += 1
        self.report.threads_read += 1

    def restore(self) -> None:
        """Rebuild state from an earlier attempt at this run and try its failed work again.
        A finished loop is reopened only if a search failed, since its results were never seen."""
        rows = self.conn.execute(
            "SELECT key, status, reason FROM work_items WHERE run_id = ? AND stage = ? ORDER BY id",
            (self.run_id, STAGE)).fetchall()
        work = [(json.loads(r["key"]), r) for r in rows if r["key"] != LOOP_KEY]
        self.finished = any(r["key"] == LOOP_KEY and r["status"] == "done" for r in rows) \
            and not any(key[0] == "search" and r["status"] == "failed" for key, r in work)
        for key, row in work:
            if key[0] != "search":
                continue
            if row["status"] == "failed":
                self.search(key[2], key[1])
            elif not self.finished:
                self.search(key[2], key[1], outcome=row["reason"])
        for key, row in work:
            if key[0] == "read" and row["status"] == "failed" and self.reads_left:
                self.read(key[1])

    def prompt(self, round_no: int, searching: bool) -> str:
        seeds, limits = self.lens.seeds, self.limits
        lines = [f"ROUND {round_no} of at most {limits.rounds}.",
                 f"You may read up to {min(limits.reads_per_round, self.reads_left)} discussions this round"
                 f" ({self.reads_left} left in this run).",
                 f"You may run up to {limits.queries_per_round} searches this round." if searching
                 else "SEARCHING IS CLOSED. Only choose discussions to read.",
                 "", "SEED COMMUNITIES: " + ", ".join(seeds.communities),
                 "QUERY STYLES: " + " | ".join(seeds.query_styles),
                 "", "SEARCHES SO FAR:", *(self.history or ["(none yet)"]),
                 "", "UNREAD CANDIDATES:"]
        shown = list(self.unread.values())[-MAX_CANDIDATES_SHOWN:]
        lines += [candidate_line(label, self.labels[label], self.lens.ignore) for label in shown]
        if not shown:
            lines.append("(none)")
        return "\n".join(lines)

    def choices(self, data: object, searching: bool) -> tuple[list[tuple[str, str]], list[str], bool]:
        """The valid part of the model's answer: (query, community) pairs, refs to read, stop."""
        if not isinstance(data, dict) or not isinstance(data.get("queries"), list) \
                or not isinstance(data.get("read"), list):
            raise ValueError("response has no 'queries' and 'read' lists")
        refs: list[str] = []
        for label in data["read"]:
            item = self.labels.get(label) if isinstance(label, str) else None
            if item and item.external_id in self.unread and item.external_id not in refs:
                refs.append(item.external_id)
        stop = data.get("stop") is True
        queries = clean_queries(data["queries"], self.searched) if searching and not stop else []
        return queries[:self.limits.queries_per_round], \
            refs[:min(self.limits.reads_per_round, self.reads_left)], stop


@dataclass
class TopUpReport:
    completed: int = 0           # discussions that gained comments
    gained: int = 0
    stopped: bool = False        # by the user, a cap, or a source that keeps failing
    problem: str = ""            # why hidden comments could not be loaded


def waiting_for_comments(conn: sqlite3.Connection, source: Source) -> int:
    """Discussions whose hidden comments failed to load and should be tried again."""
    return conn.execute("SELECT COUNT(*) FROM items WHERE source = ? AND comments_retry > 0",
                        (source.name,)).fetchone()[0]


def top_up(conn: sqlite3.Connection, source: Source, lens: Lens) -> TopUpReport:
    """Load comments still hidden in stored discussions: those that failed before, and those stored
    before hidden comments were tracked. Discussions known to be complete cost nothing."""
    report = TopUpReport()
    failures = 0
    for row in conn.execute("SELECT id, external_id, comments_retry FROM items WHERE source = ?"
                            " AND (comments_retry > 0 OR comments_hidden IS NULL) ORDER BY id",
                            (source.name,)).fetchall():
        count = "SELECT COUNT(*) FROM comments WHERE item_id = ?"
        before = conn.execute(count, (row["id"],)).fetchone()[0]
        ref = row["external_id"]
        try:
            thread = source.fetch_thread(ref) if row["comments_retry"] else source.recheck(ref)
        except BudgetExceeded:
            report.stopped = True
            break
        except SourceError as exc:
            log.warning("completing %s failed: %s", ref, exc)
            note_failed_comments(conn, row["id"])
            report.problem = str(exc)[:200]
            conn.commit()
            thread = None
            failures += 1
        else:
            failures = failures + 1 if thread is not None and thread.retry else 0
        if thread is not None:
            report.problem = thread.problem or report.problem
            flag_item(conn, save_thread(conn, thread), lens.ignore)
            gained = conn.execute(count, (row["id"],)).fetchone()[0] - before
            report.gained += gained
            report.completed += gained > 0
        if failures >= MAX_FAILURES_IN_A_ROW:
            report.stopped = True
            break
    return report


def collect(conn: sqlite3.Connection, llm: LLM, source: Source, *, run_id: int, lens: Lens, model: str,
            limits: CollectConfig) -> CollectReport:
    """Run (or continue) the collect loop. Never raises for source, model or budget problems."""
    c = _Collector(conn, source, run_id, lens, limits)

    def end(status: str, why: str) -> CollectReport:
        c.report.stopped_because = why
        mark_work(conn, run_id, STAGE, LOOP_KEY, "done" if c.finished else status, why)
        return c.report

    try:
        c.restore()
        if c.finished:
            return end("done", "already finished; retried failed work only")
        poor_rounds = 0
        for round_no in range(1, limits.rounds + 1):
            if not c.reads_left:
                return end("done", "thread limit reached")
            # The last round is for reading: new candidates could not be read any more.
            last = round_no == limits.rounds and round_no > 1
            searching = poor_rounds < limits.max_poor_rounds and not last
            if not searching and not c.unread:
                return end("done", "searches stopped finding new discussions")
            response = llm.complete_json(stage=STAGE, model=model, system=lens.prompts["collect"],
                                         prompt=c.prompt(round_no, searching), schema=COLLECT_SCHEMA)
            queries, refs, stop = c.choices(response.data, searching)
            for ref in refs:
                c.read(ref)
            if stop:
                return end("done", "the model found nothing more worth doing")
            if not queries and not refs:
                return end("done", "no further searches or reads were chosen")
            new = sum(c.search(query, community) for query, community in queries)
            if searching:
                poor_rounds = poor_rounds + 1 if new < limits.min_new_per_round else 0
        return end("done", "round limit reached")
    except BudgetExceeded as exc:
        c.report.stopped_by_budget = True
        return end("pending", str(exc))
    except (LLMError, ValueError, _SourceDown) as exc:
        log.warning("collect stopped: %s", exc)
        return end("failed", str(exc)[:500])
