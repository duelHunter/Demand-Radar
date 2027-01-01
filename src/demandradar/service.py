"""What the interface can do: start, continue and stop research, change settings, read results.

One job runs at a time, on a background thread with its own database connection. Every other
method opens a short-lived connection, so the interface stays responsive while a job runs.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import threading
import tomllib
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, ContextManager, Iterator

from .core import db
from .core.budget import Budget, BudgetExceeded
from .core.config import Config, ConfigError, from_dict
from .core.lens import Lens, load_lens
from .llm.client import LLM, ClaudeCodeLLM, LLMError, MeteredLLM, find_claude
from .pipeline import ONLY_COMMENTS, run_focus, run_stages, write_report
from .render.brief import idea_brief, render_brief
from .render.evidence import comment_coverage, idea_evidence, idea_review, mask, payment_search
from .render.pdf import PdfError, to_pdf
from .render.report import render_report
from .sources.base import Source
from .sources.mcp_client import McpClient
from .sources.reddit import RedditSource
from .stages.brief import current_version, write_brief
from .stages.cluster import merge_ideas, merged_ideas, unmerge_idea
from .stages.focus import begin, focus_of
from .stages.review import review_ideas, review_is_current
from .stages.score import ScoredIdea, rank_ideas

log = logging.getLogger(__name__)

CONFIG_FILES = ("demandradar.toml", "demandradar.example.toml")   # the first that exists is used
SETTINGS_FILE = "demandradar.settings.json"
MAX_WEIGHT = 50

# Settings the interface may change: name -> (config section, key, lowest, highest).
LIMITS = {
    "max_threads": ("collect", "max_threads", 1, 1000),
    "max_ideas": ("validate", "max_ideas", 0, 100),
    "max_reviews": ("review", "max_ideas", 0, 100),
}


class UserError(RuntimeError):
    """A problem the user can fix; its message is shown as it is."""


@dataclass
class Job:
    mode: str                          # "run", "resume", "idea", "brief" or "review"
    budget: Budget
    started_at: str = field(default_factory=db.utcnow)
    run_id: int | None = None
    idea_id: int | None = None         # the idea it is about, if it is about one
    lines: list[str] = field(default_factory=list)
    running: bool = True
    complete: bool = False
    error: str | None = None
    thread: threading.Thread | None = None

    def view(self) -> dict[str, Any]:
        b = self.budget
        return {"mode": self.mode, "idea": self.idea_id, "started_at": self.started_at, "run_id": self.run_id, "lines": list(self.lines),
                "running": self.running, "stopping": self.running and b.stopped, "stopped": b.stopped,
                "complete": self.complete, "error": self.error,
                "usage": {"calls": b.mcp_calls, "max_calls": b.max_mcp_calls,
                          "input_tokens": b.input_tokens, "output_tokens": b.output_tokens}}


@contextmanager
def open_reddit(cfg: Config, conn: sqlite3.Connection, budget: Budget, refresh: bool) -> Iterator[Source]:
    client = McpClient(cfg.mcp["reddit"])
    try:
        client.start()
    except (RuntimeError, TimeoutError, ValueError) as exc:
        raise UserError(f"Could not connect to Reddit: {exc}") from exc
    try:
        yield RedditSource.create(conn, client, budget, cfg.cache, refresh=refresh)
    finally:
        client.close()


def claude_path(cfg: Config) -> str | None:
    """The configured Claude program, else the one on PATH, else None."""
    try:
        configured = find_claude(cfg.llm.claude_binary)
    except LLMError:
        configured = None
    return configured or shutil.which("claude")


def open_claude(cfg: Config) -> LLM:
    return ClaudeCodeLLM(binary=claude_path(cfg), timeout=cfg.llm.timeout)


class Service:
    def __init__(self, root: str | Path, *, open_llm: Callable[[Config], LLM] = open_claude,
                 open_source: Callable[[Config, sqlite3.Connection, Budget, bool], ContextManager[Source]]
                 = open_reddit):
        self.root = Path(root)
        self.open_llm, self.open_source = open_llm, open_source
        self.job: Job | None = None
        self._lock = threading.Lock()
        self._pdf_lock = threading.Lock()

    # -- configuration --

    def _overrides(self) -> dict[str, Any]:
        path = self.root / SETTINGS_FILE
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ConfigError(f"{SETTINGS_FILE} is damaged; delete it to go back to the defaults") from exc
        return data if isinstance(data, dict) else {}

    def _save_overrides(self, data: dict[str, Any]) -> None:
        path = self.root / SETTINGS_FILE
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temp.replace(path)

    def config(self) -> Config:
        raw: dict[str, Any] = {}
        for name in CONFIG_FILES:
            if (self.root / name).is_file():
                try:
                    raw = tomllib.loads((self.root / name).read_text(encoding="utf-8"))
                except tomllib.TOMLDecodeError as exc:
                    raise ConfigError(f"{name}: {exc}") from exc
                break
        saved = self._overrides()
        for name, (section, key, _, _) in LIMITS.items():
            if name in saved:
                raw.setdefault(section, {})[key] = saved[name]
        return from_dict(raw)

    def lens(self, cfg: Config) -> Lens:
        return load_lens(self.root / cfg.lenses_dir, cfg.lens, self._overrides().get("weights"))

    def save_limits(self, values: dict[str, Any]) -> None:
        data = self._overrides()
        for name, value in values.items():
            if name not in LIMITS:
                raise UserError(f"Unknown setting: {name}")
            low, high = LIMITS[name][2:]
            if type(value) is not int or not low <= value <= high:
                raise UserError(f"{name.replace('_', ' ')} must be a whole number from {low} to {high}.")
            data[name] = value
        self._save_overrides(data)

    def save_weights(self, weights: dict[str, Any] | None) -> None:
        """Store new weights, or go back to the lens's own with None."""
        data = self._overrides()
        if weights is None:
            data.pop("weights", None)
        else:
            cfg = self.config()
            known = load_lens(self.root / cfg.lenses_dir, cfg.lens).rubric.weights
            for name, value in weights.items():
                if name not in known or isinstance(value, bool) or not isinstance(value, (int, float)) \
                        or not 0 <= value <= MAX_WEIGHT:
                    raise UserError(f"Weights must be numbers from 0 to {MAX_WEIGHT}.")
            load_lens(self.root / cfg.lenses_dir, cfg.lens, weights)     # checks the combination
            data["weights"] = weights
        self._save_overrides(data)

    def _key_name(self, cfg: Config) -> str | None:
        reddit = cfg.mcp.get("reddit")
        return reddit.env_passthrough[0] if reddit and reddit.env_passthrough else None

    def set_key(self, key: str) -> None:
        """Keep the Reddit key in memory for this session. It is never written to disk or sent back."""
        name = self._key_name(self.config())
        if name is None:
            raise UserError("The configuration does not use a Reddit key.")
        if not key.strip() or len(key) > 500 or not key.strip().isprintable():
            raise UserError("Enter your Reddit API key.")
        os.environ[name] = key.strip()

    def setup(self, cfg: Config) -> dict[str, Any]:
        """What is needed for a run and whether it is there."""
        reddit = cfg.mcp.get("reddit")
        command = reddit.command if reddit else None
        key = self._key_name(cfg)
        return {"claude": claude_path(cfg) is not None, "reddit_configured": reddit is not None,
                "command": command, "command_found": command is None or shutil.which(command) is not None,
                "key_name": key, "key_set": key is None or bool(os.environ.get(key))}

    # -- database --

    def _db_path(self, cfg: Config) -> Path:
        return self.root / cfg.db_path

    @contextmanager
    def _reading(self, cfg: Config) -> Iterator[sqlite3.Connection | None]:
        """A connection, or None when nothing has been stored yet (reading must not create a file)."""
        path = self._db_path(cfg)
        if not path.is_file():
            yield None
            return
        conn = db.connect(path)
        try:
            yield conn
        finally:
            conn.close()

    @staticmethod
    def _latest_run(conn: sqlite3.Connection) -> dict[str, Any] | None:
        run = conn.execute("SELECT id, lens, started_at FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        if run is None:
            return None
        stages = conn.execute("SELECT key, status, reason FROM work_items WHERE run_id = ? AND stage = 'pipeline' ORDER BY id",
                              (run["id"],)).fetchall()
        return {"id": run["id"], "lens": run["lens"], "started_at": run["started_at"], "idea": focus_of(conn, run["id"]),
                "stages": [{"name": s["key"], "status": s["status"]} for s in stages],
                "unfinished": [s["key"] for s in stages if s["status"] != "done"],
                "only_comments": {s["reason"] for s in stages if s["status"] != "done"} == {ONLY_COMMENTS}}

    # -- jobs --

    def start(self, mode: str, *, collect: bool = True, refresh: bool = False,
              idea_id: int | None = None) -> None:
        with self._lock:
            if self.job and self.job.running:
                raise UserError("Research is already running.")
            cfg = self.config()
            lens = self.lens(cfg)
            run_id = None
            if mode == "resume":
                with self._reading(cfg) as conn:
                    run = self._latest_run(conn) if conn else None
                if run is None or not run["unfinished"]:
                    raise UserError("There is nothing to continue.")
                if run["lens"] != cfg.lens:
                    raise UserError(f"The last run used lens {run['lens']!r}, but the settings say {cfg.lens!r}.")
                run_id = run["id"]
                # Only these stages need Reddit. A run on stored discussions has neither.
                collect, refresh = bool({"collect", "validate", "focus"} & set(run["unfinished"])), False
                idea_id = run["idea"]
            elif mode in ("idea", "brief", "review"):
                with self._reading(cfg) as conn:
                    if type(idea_id) is not int or conn is None or \
                            not conn.execute("SELECT 1 FROM ideas WHERE id = ?", (idea_id,)).fetchone():
                        raise UserError("That idea no longer exists.")
                collect, refresh = mode == "idea", False
                if collect and not self.setup(cfg)["key_set"]:
                    raise UserError("Enter your Reddit API key first.")
            elif mode != "run":
                raise UserError("Unknown action.")
            elif not collect:
                with self._reading(cfg) as conn:
                    if conn is None or not conn.execute("SELECT 1 FROM items LIMIT 1").fetchone():
                        raise UserError("There are no stored discussions yet.")
            if collect and "reddit" not in cfg.mcp:
                raise UserError("Reddit is not configured. Add an [mcp.reddit] section to demandradar.toml.")
            job = Job(mode, Budget.from_config(cfg.budget), run_id=run_id,
                      idea_id=idea_id if mode != "run" else None)
            job.thread = threading.Thread(target=self._work, args=(job, cfg, lens, collect, refresh),
                                          name="research", daemon=True)
            self.job = job
            job.thread.start()

    def stop(self) -> None:
        if self.job and self.job.running:
            self.job.budget.stop()

    def _work(self, job: Job, cfg: Config, lens: Lens, collect: bool, refresh: bool) -> None:
        conn: sqlite3.Connection | None = None
        try:
            llm = self.open_llm(cfg)
            conn = db.connect(self._db_path(cfg))
            if job.mode == "brief":
                self._write_brief(job, cfg, lens, conn, llm)
            elif job.mode == "review":
                self._review_one(job, cfg, lens, conn, llm)
            elif collect:
                job.lines.append("Connecting to Reddit...")
                with self.open_source(cfg, conn, job.budget, refresh) as source:
                    self._run(job, cfg, lens, conn, llm, source)
            else:
                self._run(job, cfg, lens, conn, llm, None)
        except (UserError, LLMError) as exc:
            job.error = str(exc)
        except Exception as exc:     # a job must never die silently
            log.exception("research failed")
            job.error = f"Unexpected problem: {exc}"
        finally:
            if conn is not None:
                conn.close()
            job.running = False

    def _run(self, job: Job, cfg: Config, lens: Lens, conn: sqlite3.Connection, llm: LLM,
             source: Source | None) -> None:
        if job.budget.stopped:
            return                   # stopped while connecting; nothing was recorded
        if job.run_id is None:       # a run is recorded only once everything it needs is ready
            job.run_id = db.start_run(conn, cfg.lens, cfg.hash())
            if job.idea_id is not None:
                begin(conn, job.run_id, job.idea_id)
        stages = run_stages if job.idea_id is None else run_focus
        job.complete = stages(conn, MeteredLLM(llm, conn, job.budget), source, cfg, lens, job.run_id, job.lines.append)
        write_report(conn, lens, self.root / cfg.output_dir)

    def _write_brief(self, job: Job, cfg: Config, lens: Lens, conn: sqlite3.Connection, llm: LLM) -> None:
        """Not recorded as a run, so an unfinished run can still be continued afterwards."""
        idea = self._find(conn, lens, job.idea_id)[1]
        job.lines.append("Writing the brief...")
        try:
            written = write_brief(conn, MeteredLLM(llm, conn, job.budget), idea, lens=lens, model=cfg.models.brief)
        except BudgetExceeded as exc:
            raise UserError("Stopped before the brief was written.") from exc
        except ValueError as exc:
            raise UserError(f"The brief could not be written: {exc}. Try again.") from exc
        job.lines.append(f"The brief for \"{mask(idea.title)}\" is {'ready' if written else 'already up to date'}.")
        job.complete = True

    def _review_one(self, job: Job, cfg: Config, lens: Lens, conn: sqlite3.Connection, llm: LLM) -> None:
        """Like a brief, not recorded as a run."""
        idea = self._find(conn, lens, job.idea_id)[1]
        job.lines.append("Reviewing the idea...")
        done = review_ideas(conn, MeteredLLM(llm, conn, job.budget), run_id=None, lens=lens, models=cfg.models,
                            limits=cfg.review, only=idea.idea_id)
        if done.stopped_because:
            raise UserError("Stopped before the review was finished.")
        if done.failed:
            raise UserError("The review failed. Try again.")
        rank, now = self._find(conn, lens, idea.idea_id)
        job.lines.append(f"\"{mask(idea.title)}\" is now number {rank}, with a score of {now.total:g}." if done.reviewed
                         else "The review is already up to date.")
        write_report(conn, lens, self.root / cfg.output_dir)
        job.complete = True

    # -- merging ideas --

    def _change_ideas(self, change: Callable[[sqlite3.Connection], Any]) -> dict[str, Any]:
        """Apply a change made by hand and return the new results. Never while a job is using the ideas."""
        with self._lock:
            if self.job and self.job.running:
                raise UserError("Wait until the current research has finished.")
            cfg = self.config()
            lens = self.lens(cfg)
            with self._reading(cfg) as conn:
                if conn is None:
                    raise UserError("There are no results yet.")
                change(conn)
                write_report(conn, lens, self.root / cfg.output_dir)
        return self.results()

    def merge(self, keep_id: Any, drop_id: Any) -> dict[str, Any]:
        """Move everything known about one idea into another."""
        def change(conn: sqlite3.Connection) -> None:
            for i in (keep_id, drop_id):
                if type(i) is not int or not conn.execute("SELECT 1 FROM ideas WHERE id = ?", (i,)).fetchone():
                    raise UserError("That idea no longer exists.")
            if keep_id == drop_id:
                raise UserError("Choose a different idea to merge.")
            merge_ideas(conn, keep_id, drop_id)
        return self._change_ideas(change)

    def unmerge(self, keep_id: Any) -> dict[str, Any]:
        """Undo the latest merge into an idea."""
        def change(conn: sqlite3.Connection) -> None:
            if type(keep_id) is not int or not merged_ideas(conn, keep_id):
                raise UserError("There is no merge to undo.")
            unmerge_idea(conn, keep_id)
        return self._change_ideas(change)

    # -- what the interface shows --

    @staticmethod
    def _find(conn: sqlite3.Connection | None, lens: Lens, idea_id: Any) -> tuple[int, ScoredIdea]:
        """An idea and its rank."""
        for rank, scored in enumerate(rank_ideas(conn, lens.rubric) if conn else (), 1):
            if scored.idea_id == idea_id:
                return rank, scored
        raise UserError("That idea no longer exists.")

    def state(self) -> dict[str, Any]:
        cfg = self.config()
        counts = {"discussions": 0, "quotes": 0, "ideas": 0}
        run = None
        with self._reading(cfg) as conn:
            if conn:
                for name, table in (("discussions", "items"), ("quotes", "claims"), ("ideas", "ideas")):
                    counts[name] = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                run = self._latest_run(conn)
        c, v = cfg.collect, cfg.validate
        return {"job": self.job.view() if self.job else None, "run": run, "counts": counts, "setup": self.setup(cfg),
                # For showing roughly how many Reddit calls the chosen limits lead to.
                "effort": {"max_rounds": c.max_rounds, "reads_per_round": c.reads_per_round,
                           "queries_per_round": c.queries_per_round,
                           "queries_per_idea": v.queries_per_idea, "reads_per_idea": v.reads_per_idea,
                           "calls_per_review": 2 + cfg.review.scorer_runs,
                           "focus_queries": cfg.focus.queries, "focus_reads": cfg.focus.reads},
                "limits": {name: getattr(getattr(cfg, section), key) for name, (section, key, _, _) in LIMITS.items()}}

    @staticmethod
    def _summary(s: ScoredIdea, checked: str | None) -> dict[str, Any]:
        return {"id": s.idea_id, "title": mask(s.title), "problem": mask(s.problem), "score": s.total,
                "provisional": s.provisional, "validation": s.validation, "payment": str(s.payment_status),
                "payment_search": checked, "buyer": s.buyer_type, "unsettled": bool(s.unsettled),
                "discussions": s.independence.independent_discussions, "threads": s.independence.threads,
                "authors": s.independence.authors}

    def results(self) -> dict[str, Any]:
        cfg = self.config()
        weights = self.lens(cfg).rubric.weights
        defaults = load_lens(self.root / cfg.lenses_dir, cfg.lens).rubric.weights
        ideas: list[dict[str, Any]] = []
        coverage = None
        with self._reading(cfg) as conn:
            if conn:
                ideas = [self._summary(s, payment_search(conn, s.idea_id))
                         for s in rank_ideas(conn, self.lens(cfg).rubric)]
                coverage = asdict(comment_coverage(conn))
        return {"ideas": ideas, "coverage": coverage, "weights": weights, "default_weights": defaults, "max_weight": MAX_WEIGHT}

    def idea(self, idea_id: int) -> dict[str, Any]:
        cfg = self.config()
        lens = self.lens(cfg)
        with self._reading(cfg) as conn:
            scored = self._find(conn, lens, idea_id)[1]
            review, brief = idea_review(conn, idea_id), idea_brief(conn, idea_id)
            if brief:
                brief["current"] = brief.pop("version") == current_version(conn, scored, lens)
            return {**self._summary(scored, payment_search(conn, idea_id)),
                    "merged": [mask(m["title"]) for m in merged_ideas(conn, idea_id)],
                    "review_current": review_is_current(conn, scored, lens, cfg.review.scorer_runs),
                    "review": {name: asdict(side) for name, side in review.items()} if review else None,
                    "brief": brief,
                    "criteria": [{**asdict(c), "basis": mask(c.basis)} for c in scored.criteria],
                    "evidence": asdict(idea_evidence(conn, idea_id))}

    def report(self) -> str:
        cfg = self.config()
        with self._reading(cfg) as conn:
            if conn is None:
                raise UserError("There are no results yet.")
            return render_report(conn, self.lens(cfg).rubric)

    def report_pdf(self) -> bytes:
        return self._pdf(self.report())

    def brief_pdf(self, idea_id: Any) -> bytes:
        cfg = self.config()
        with self._reading(cfg) as conn:
            rank, idea = self._find(conn, self.lens(cfg), idea_id)
            brief = idea_brief(conn, idea.idea_id)
            if brief is None:
                raise UserError("This idea has no brief yet.")
            text = render_brief(conn, idea, rank, brief)
        return self._pdf(text, title="Demand Radar brief", one_page=True)

    def _pdf(self, text: str, **options: Any) -> bytes:
        with self._pdf_lock:         # one browser at a time
            try:
                return to_pdf(text, **options)
            except PdfError as exc:
                raise UserError(str(exc)) from exc
