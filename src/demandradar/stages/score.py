"""Stage 6: score and rank ideas. Plain code over stored evidence, so re-ranking is free.

Two criteria are computed here: repeated demand (from independent discussions) and willingness
to pay (from the strongest payment evidence). The others are judgements that the review panel
stores in `scores`; until it has, they are left out, the remaining weights are rescaled, and the
idea is marked provisional. A missing value is never treated as zero.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from statistics import median

from ..core.invariants import Independence, independence
from ..core.lens import DEMAND, PAYMENT, Rubric
from ..core.models import PaymentStatus
from .cluster import payment_status_from_claims, supporting_kinds


@dataclass(frozen=True)
class CriterionScore:
    name: str
    weight: float
    value: float | None        # 0-100; None = not judged yet, or no payment evidence
    basis: str
    counted: bool              # whether it entered the total


@dataclass(frozen=True)
class ScoredIdea:
    idea_id: int
    title: str
    problem: str
    total: float               # 0-100
    coverage: float            # share of the non-payment weight that has a value, 0-1
    validation: str            # Strong, Moderate or Weak: about demand only
    payment_status: PaymentStatus
    buyer_type: str | None
    independence: Independence
    criteria: tuple[CriterionScore, ...]

    @property
    def provisional(self) -> bool:
        return self.coverage < 1


def demand_value(rubric: Rubric, discussions: int) -> float:
    reached = [value for count, value in rubric.demand_points if discussions >= count]
    return reached[-1] if reached else 0.0


def validation_label(rubric: Rubric, discussions: int) -> str:
    if discussions >= rubric.strong_from:
        return "Strong"
    return "Moderate" if discussions >= rubric.moderate_from else "Weak"


def combine(weights: dict[str, float], values: dict[str, float]) -> tuple[float, bool]:
    """Weighted average of the values present, and whether payment evidence was counted.

    Payment evidence can only raise a score: a weak signal that would pull the average down is
    shown but not counted, so an idea never does worse than with no payment evidence at all.
    """
    def average(names: list[str]) -> float:
        total = sum(weights[n] for n in names)
        return sum(weights[n] * values[n] for n in names) / total if total else 0.0

    others = [n for n in weights if n in values and n != PAYMENT]
    without = average(others)
    if PAYMENT not in values or weights[PAYMENT] == 0:
        return without, False
    with_payment = average([*others, PAYMENT])
    return (with_payment, True) if with_payment > without else (without, False)


def _judged(conn: sqlite3.Connection, idea_id: int) -> dict[str, tuple[float, str]]:
    """Median of the latest scorer version's repeated scores, per criterion."""
    rows = conn.execute(
        "SELECT criterion, value, rationale FROM scores WHERE idea_id = ? AND scorer_version IS"
        " (SELECT scorer_version FROM scores WHERE idea_id = ? ORDER BY id DESC LIMIT 1) ORDER BY id",
        (idea_id, idea_id),
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for r in rows:
        grouped.setdefault(r["criterion"], []).append(r)
    return {name: (float(median(r["value"] for r in rs)), rs[-1]["rationale"] or "judged by the review panel")
            for name, rs in grouped.items()}


def score_idea(conn: sqlite3.Connection, idea: sqlite3.Row, rubric: Rubric) -> ScoredIdea:
    ind = independence(conn, idea["id"])
    n = ind.independent_discussions
    found = {k: v for k, v in rubric.payment_values.items() if k in supporting_kinds(conn, idea["id"])}
    judged = {k: v for k, v in _judged(conn, idea["id"]).items() if k in rubric.weights}

    values = {name: value for name, (value, _) in judged.items()}
    values.pop(PAYMENT, None)                  # always computed, never judged
    values[DEMAND] = demand_value(rubric, n)
    basis = {name: why for name, (_, why) in judged.items()}
    basis[DEMAND] = f"{n} independent discussion{'' if n == 1 else 's'}"
    basis[PAYMENT] = "no payment evidence found; left out, not penalised"
    if found:
        best = max(found, key=lambda k: found[k])
        values[PAYMENT] = found[best]
        basis[PAYMENT] = f"strongest evidence: {best}"

    total, payment_counted = combine(rubric.weights, values)
    if found and not payment_counted:
        basis[PAYMENT] += "; not counted, because it would lower the score"
    other_weight = sum(w for name, w in rubric.weights.items() if name != PAYMENT)
    return ScoredIdea(
        idea_id=idea["id"], title=idea["title"], problem=idea["problem"] or "",
        total=round(total, 1),
        coverage=sum(rubric.weights[name] for name in values if name != PAYMENT) / other_weight,
        validation=validation_label(rubric, n),
        payment_status=payment_status_from_claims(conn, idea["id"]),
        buyer_type=idea["buyer_type"], independence=ind,
        criteria=tuple(
            CriterionScore(name, w, values.get(name), basis.get(name, "not judged yet"),
                           counted=w > 0 and (payment_counted if name == PAYMENT else name in values))
            for name, w in rubric.weights.items()
        ),
    )


def rank_ideas(conn: sqlite3.Connection, rubric: Rubric) -> list[ScoredIdea]:
    """Every idea, best first. Ties go to the one with more independent discussions."""
    ideas = [score_idea(conn, row, rubric) for row in conn.execute("SELECT * FROM ideas ORDER BY id")]
    return sorted(ideas, key=lambda s: (-s.total, -s.independence.independent_discussions,
                                        -s.independence.authors, s.idea_id))
