"""Stage 5: the review panel. For each promising idea an advocate argues for it, a skeptic argues
against it, and a scorer who has read both judges the criteria that cannot be computed.

Rules enforced in code: every argument cites quotes that were shown and belong to the idea, or it is
redone once and then rejected; the scorer never sees the idea's score or rank and judges several
times. An idea's review is replaced as a whole, and only when its evidence or the prompts changed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from dataclasses import dataclass
from itertools import zip_longest
from typing import Any, Callable

from ..core.budget import BudgetExceeded
from ..core.config import ModelsConfig, ReviewConfig
from ..core.db import mark_work
from ..core.invariants import require_valid_citations
from ..core.lens import DEMAND, PAYMENT, Lens
from ..core.models import PaymentStatus, ReviewAgent
from ..llm.client import LLM, LLMError
from ..llm.prompts import prompt_version
from ..render.evidence import Quote, idea_evidence
from .score import ScoredIdea, rank_ideas

log = logging.getLogger(__name__)

STAGE = "review"
MAX_FAILURES_IN_A_ROW = 3
TRIES = 2                      # an answer that breaks the rules is asked for once more
MAX_POINTS = 4
MAX_TEXT = 600
MAX_QUOTE_CHARS = 300
# Quotes shown per section, spread over the discussions.
SHOWN = (("demand", "PEOPLE WHO WANT IT OR HAVE THE PROBLEM", 30), ("payment", "PAYMENT EVIDENCE", 15),
         ("tools", "EXISTING TOOLS", 25), ("against", "EVIDENCE AGAINST", 25))
_LABEL = re.compile(r"\bC(\d+)\b")
_LABELS = re.compile(r"\s*[(\[]\s*C\d+(?:\s*[,;]\s*C\d+)*\s*[)\]]")

ARGUMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "points": {"type": "array", "items": {
            "type": "object",
            "properties": {"text": {"type": "string"}, "claims": {"type": "array", "items": {"type": "integer"}}},
            "required": ["text", "claims"]}},
        "verdict": {"type": "string"},
    },
    "required": ["points", "verdict"],
}


def score_schema(criteria: tuple[str, ...]) -> dict[str, Any]:
    entry = {"type": "object",
             "properties": {"criterion": {"type": "string", "enum": list(criteria)}, "value": {"type": "number"},
                            "rationale": {"type": "string"}},
             "required": ["criterion", "value", "rationale"]}
    return {"type": "object", "properties": {"scores": {"type": "array", "items": entry}}, "required": ["scores"]}


@dataclass
class ReviewReport:
    reviewed: int = 0
    failed: int = 0
    left: int = 0                # qualify, but over this run's limit
    stopped_because: str = ""


@dataclass(frozen=True)
class Brief:
    """What the panel is shown about one idea."""

    text: str
    claim_ids: frozenset[int]


@dataclass(frozen=True)
class Argument:
    points: tuple[tuple[str, tuple[int, ...]], ...]
    verdict: str

    def text(self) -> str:
        lines = [f"- {text} ({', '.join(f'C{c}' for c in claims)})" for text, claims in self.points]
        return "\n".join([*lines, f"In short: {self.verdict}"])


def _spread(quotes: tuple[Quote, ...], limit: int) -> list[Quote]:
    """One quote from each discussion in turn, so a long discussion does not crowd out the others."""
    by_place: dict[str, list[Quote]] = {}
    for q in quotes:
        by_place.setdefault(q.url or q.where, []).append(q)
    turns = zip_longest(*by_place.values())
    return [q for turn in turns for q in turn if q is not None][:limit]


def build_brief(conn: sqlite3.Connection, idea: ScoredIdea) -> Brief:
    evidence = idea_evidence(conn, idea.idea_id)
    ind = idea.independence
    lines = [f"IDEA: {idea.title}", f"PROBLEM: {idea.problem}",
             f"INDEPENDENT DISCUSSIONS: {ind.independent_discussions}"]
    places: dict[str, str] = {}
    ids: set[int] = set()
    for name, heading, limit in SHOWN:
        quotes = getattr(evidence, name)
        chosen = _spread(quotes, limit)
        count = f" ({len(chosen)} of {len(quotes)} shown)" if len(chosen) < len(quotes) else ""
        lines += ["", f"{heading}{count}:"]
        for q in chosen:
            place = places.setdefault(q.url or q.where, f"D{len(places) + 1}")
            ids.add(q.claim_id)
            lines.append(f"C{q.claim_id} [{place}; {', '.join(q.notes)}] \"{q.text[:MAX_QUOTE_CHARS]}\"")
        if not chosen:
            lines.append("(none found)")
    lines += ["", "DISCUSSIONS:", *(f"{label}: {next(q.where for q in _all(evidence) if (q.url or q.where) == key)}"
                                    for key, label in places.items())]
    return Brief("\n".join(lines), frozenset(ids))


def _all(evidence: Any) -> list[Quote]:
    return [q for name, _, _ in SHOWN for q in getattr(evidence, name)]


def judged_criteria(lens: Lens) -> tuple[str, ...]:
    return tuple(name for name in lens.rubric.weights if name not in (DEMAND, PAYMENT))


def review_is_current(conn: sqlite3.Connection, idea: ScoredIdea, lens: Lens, runs: int) -> bool:
    """False if the idea has no review, or its evidence or a prompt changed since."""
    return _stored_version(conn, idea.idea_id) == _version(build_brief(conn, idea), lens, runs)


def _stored_version(conn: sqlite3.Connection, idea_id: int) -> str | None:
    row = conn.execute("SELECT scorer_version FROM scores WHERE idea_id = ? ORDER BY id DESC LIMIT 1",
                       (idea_id,)).fetchone()
    return row["scorer_version"] if row else None


def _version(brief: Brief, lens: Lens, runs: int) -> str:
    """Changes with the evidence or a prompt, which is when a review is out of date."""
    prompts = "".join(prompt_version(lens.prompts[str(a)]) for a in ReviewAgent)
    blob = "\n".join([brief.text, prompts, *sorted(judged_criteria(lens)), str(runs)])
    return "r-" + hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# --- checking answers ---


def clean_text(value: object, shown: frozenset[int]) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("an empty text was returned")
    unknown = {int(c) for c in _LABEL.findall(value)} - shown
    if unknown:
        raise ValueError(f"cited quotes that were not shown: {sorted(unknown)}")
    return " ".join(_LABELS.sub("", value).split())[:MAX_TEXT]


def read_argument(data: object, shown: frozenset[int]) -> Argument:
    if not isinstance(data, dict) or not isinstance(data.get("points"), list) or not data["points"]:
        raise ValueError("response has no points")
    points = []
    for p in data["points"][:MAX_POINTS]:
        cited = p.get("claims") if isinstance(p, dict) else None
        if not isinstance(cited, list) or not cited or any(type(c) is not int for c in cited):
            raise ValueError("a point cites no quote")
        if set(cited) - shown:
            raise ValueError(f"cited quotes that were not shown: {sorted(set(cited) - shown)}")
        points.append((clean_text(p.get("text"), shown), tuple(dict.fromkeys(cited))))
    return Argument(tuple(points), clean_text(data.get("verdict"), shown))


def read_scores(data: object, criteria: tuple[str, ...], shown: frozenset[int]) -> dict[str, tuple[float, str]]:
    if not isinstance(data, dict) or not isinstance(data.get("scores"), list):
        raise ValueError("response has no 'scores' list")
    out: dict[str, tuple[float, str]] = {}
    for s in data["scores"]:
        name = s.get("criterion") if isinstance(s, dict) else None
        value = s.get("value") if isinstance(s, dict) else None
        if name not in criteria or name in out:
            raise ValueError(f"unexpected or repeated criterion: {name!r}")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise ValueError(f"{name} is not a number from 0 to 100")
        out[name] = (float(value), clean_text(s.get("rationale"), shown))
    if len(out) != len(criteria):
        raise ValueError(f"criteria missing: {', '.join(c for c in criteria if c not in out)}")
    return out


def ask_checked(llm: LLM, *, stage: str, model: str, system: str, prompt: str, schema: dict[str, Any],
                read: Callable[[object], Any]) -> Any:
    """What `read` makes of the answer. If it raises ValueError, the model is told why and asked once more."""
    for attempt in range(1, TRIES + 1):
        try:
            return read(llm.complete_json(stage=stage, model=model, system=system, prompt=prompt, schema=schema).data)
        except ValueError as exc:
            if attempt == TRIES:
                raise
            prompt += f"\n\nYour previous answer was rejected: {exc}. Follow the rules exactly."


# --- the stage ---


def _review(llm: LLM, brief: Brief, lens: Lens, models: ModelsConfig, runs: int,
            ) -> tuple[dict[ReviewAgent, Argument], list[dict[str, tuple[float, str]]]]:
    def ask(agent: ReviewAgent, prompt: str, schema: dict[str, Any], read: Callable[[object], Any]) -> Any:
        try:
            return ask_checked(llm, stage=STAGE, model=getattr(models, str(agent)), system=lens.prompts[str(agent)],
                               prompt=prompt, schema=schema, read=read)
        except ValueError as exc:
            raise ValueError(f"{agent}: {exc}") from exc

    shown = brief.claim_ids
    arguments = {a: ask(a, f"REVIEW: {a}\n\n{brief.text}", ARGUMENT_SCHEMA, lambda d: read_argument(d, shown))
                 for a in (ReviewAgent.ADVOCATE, ReviewAgent.SKEPTIC)}
    sides = [f"ARGUMENT FOR:\n{arguments[ReviewAgent.ADVOCATE].text()}",
             f"ARGUMENT AGAINST:\n{arguments[ReviewAgent.SKEPTIC].text()}"]
    criteria = judged_criteria(lens)
    scores = []
    for n in range(runs):          # the order alternates, so that neither side always has the last word
        order = sides if n % 2 == 0 else sides[::-1]
        scores.append(ask(ReviewAgent.SCORER, "\n\n".join([f"REVIEW: {ReviewAgent.SCORER}", brief.text, *order]),
                          score_schema(criteria), lambda d: read_scores(d, criteria, shown)))
    return arguments, scores


def _store(conn: sqlite3.Connection, idea_id: int, version: str, arguments: dict[ReviewAgent, Argument],
           scores: list[dict[str, tuple[float, str]]]) -> None:
    for argument in arguments.values():
        require_valid_citations(conn, idea_id, [c for _, claims in argument.points for c in claims])
    conn.execute("DELETE FROM reviews WHERE idea_id = ?", (idea_id,))
    conn.execute("DELETE FROM scores WHERE idea_id = ?", (idea_id,))
    for agent, argument in arguments.items():
        conn.executemany(
            "INSERT INTO reviews (idea_id, agent, argument, cited_claim_ids, verdict) VALUES (?, ?, ?, ?, ?)",
            [(idea_id, str(agent), text, json.dumps(claims), argument.verdict) for text, claims in argument.points])
    conn.executemany(
        "INSERT INTO scores (idea_id, criterion, value, rationale, scorer_version, run_seed) VALUES (?, ?, ?, ?, ?, ?)",
        [(idea_id, name, value, why, version, n) for n, run in enumerate(scores, 1)
         for name, (value, why) in run.items()])


def _qualifies(idea: ScoredIdea, limits: ReviewConfig) -> bool:
    found = idea.independence.independent_discussions
    return found >= limits.min_discussions or (found > 0 and idea.payment_status == PaymentStatus.PROVEN)


def review_ideas(conn: sqlite3.Connection, llm: LLM, *, run_id: int | None, lens: Lens, models: ModelsConfig,
                 limits: ReviewConfig, say: Callable[[str], None] = lambda _: None,
                 only: int | None = None) -> ReviewReport:
    """Review the ideas with the best evidence that have no up-to-date review. Never raises for model
    or budget problems. Ideas already reviewed in this run count towards its limit.
    `only` reviews that one idea instead, whether or not it would be chosen. Without a run id, the
    outcome is not recorded as part of any run."""
    report = ReviewReport()
    if not judged_criteria(lens):
        return report
    waiting = []
    for idea in rank_ideas(conn, lens.rubric, judged=False):
        if _qualifies(idea, limits) if only is None else idea.idea_id == only:
            brief = build_brief(conn, idea)
            if not brief.claim_ids:
                continue             # nothing to argue from
            version = _version(brief, lens, limits.scorer_runs)
            if _stored_version(conn, idea.idea_id) != version:
                waiting.append((idea, brief, version))
    done = conn.execute("SELECT COUNT(*) FROM work_items WHERE run_id = ? AND stage = ? AND status = 'done'",
                        (run_id, STAGE)).fetchone()[0]
    now = waiting if only is not None else waiting[:max(0, limits.max_ideas - done)]
    report.left = len(waiting) - len(now)
    def record(key: str, status: str, reason: str | None = None) -> None:
        if run_id is None:
            conn.commit()
        else:
            mark_work(conn, run_id, STAGE, key, status, reason)

    failures = 0
    for idea, brief, version in now:
        key = f"{idea.idea_id}:{version}"
        try:
            arguments, scores = _review(llm, brief, lens, models, limits.scorer_runs)
            _store(conn, idea.idea_id, version, arguments, scores)
        except BudgetExceeded as exc:
            report.stopped_because = str(exc)
            break
        except (LLMError, ValueError) as exc:
            conn.rollback()
            log.warning("review of idea %s failed: %s", idea.idea_id, exc)
            record(key, "failed", str(exc)[:500])
            report.failed += 1
            failures += 1
            if failures >= MAX_FAILURES_IN_A_ROW:
                report.stopped_because = f"{failures} reviews failed in a row; last: {str(exc)[:200]}"
                break
            continue
        failures = 0
        record(key, "done")
        report.reviewed += 1
        say(f"  Reviewed {report.reviewed} of {len(now)}: {idea.title}")
    return report
