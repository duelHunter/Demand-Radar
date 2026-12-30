"""Load and check a lens: the product-specific settings that plug into the stages.

A lens folder holds rubric.toml, ignore_rules.toml, seeds.toml and prompts/*.md. Everything is
validated up front, so a mistake is reported before a run spends anything.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..llm.prompts import load_prompt
from .config import ConfigError
from .models import ClaimKind

DEMAND = "repeated_demand"
PAYMENT = "willingness_to_pay"
PAYMENT_KINDS = (ClaimKind.WTP_DIRECT, ClaimKind.WTP_SPEND, ClaimKind.WTP_MARKET, ClaimKind.WTP_COST)
MIN_MODERATE = 3   # spec: fewer than 3 independent discussions is always Weak
PROMPTS = ("collect", "extract", "cluster", "wtp", "sellers", "payment",
           "advocate", "skeptic", "scorer", "research", "brief")


@dataclass(frozen=True)
class Rubric:
    weights: dict[str, float]
    demand_points: tuple[tuple[int, float], ...]   # (independent discussions, value), ascending
    payment_values: dict[str, float]               # claim kind -> value
    moderate_from: int
    strong_from: int
    max_spread: float = 30                         # between repeated scores before an idea is unsettled


@dataclass(frozen=True)
class IgnoreRules:
    vendor_title: tuple[re.Pattern[str], ...] = ()
    vendor_text: tuple[re.Pattern[str], ...] = ()
    bot_text: tuple[re.Pattern[str], ...] = ()
    bot_authors: tuple[str, ...] = ()


@dataclass(frozen=True)
class Seeds:
    communities: tuple[str, ...]
    query_styles: tuple[str, ...]


@dataclass(frozen=True)
class Lens:
    name: str
    rubric: Rubric
    ignore: IgnoreRules
    seeds: Seeds
    prompts: dict[str, str]


def _number(value: Any, where: str, low: float = 0, high: float = 100) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ConfigError(f"{where} must be a number from {low} to {high}")
    return float(value)


def _keys(data: Any, allowed: set[str], where: str) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be a table")
    if set(data) != allowed:
        raise ConfigError(f"{where} must have exactly these keys: {', '.join(sorted(allowed))}")
    return data


def _strings(value: Any, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ConfigError(f"{where} must be a list of non-empty strings")
    return tuple(value)


def parse_rubric(data: dict[str, Any]) -> Rubric:
    data = _keys(data, {"weights", "demand", "payment", "validation", "review"}, "rubric")
    weights = data["weights"]
    if not isinstance(weights, dict) or not {DEMAND, PAYMENT} <= set(weights):
        raise ConfigError(f"rubric [weights] must include {DEMAND} and {PAYMENT}")
    weights = {k: _number(v, f"weight {k}") for k, v in weights.items()}
    if weights[DEMAND] <= 0:
        raise ConfigError(f"weight {DEMAND} must be above 0")   # the one criterion every idea has

    raw_points = _keys(data["demand"], {"points"}, "rubric [demand]")["points"]
    if not isinstance(raw_points, list) or not raw_points or \
            not all(isinstance(p, list) and len(p) == 2 and type(p[0]) is int for p in raw_points):
        raise ConfigError("rubric [demand] points must be a list of [count, value] pairs")
    points = tuple((p[0], _number(p[1], "demand value")) for p in raw_points)
    if any(a[0] >= b[0] or a[1] > b[1] for a, b in zip(points, points[1:])):
        raise ConfigError("rubric [demand] points must increase")

    kinds = {str(k) for k in PAYMENT_KINDS}
    payment = {k: _number(v, f"payment {k}") for k, v in
               _keys(data["payment"], kinds, "rubric [payment]").items()}

    labels = _keys(data["validation"], {"moderate_from", "strong_from"}, "rubric [validation]")
    moderate, strong = labels["moderate_from"], labels["strong_from"]
    if type(moderate) is not int or type(strong) is not int or not MIN_MODERATE <= moderate < strong:
        raise ConfigError(f"rubric [validation] needs {MIN_MODERATE} <= moderate_from < strong_from")
    spread = _number(_keys(data["review"], {"max_spread"}, "rubric [review]")["max_spread"], "review max_spread")
    return Rubric(weights, points, payment, moderate, strong, spread)


def parse_ignore_rules(data: dict[str, Any]) -> IgnoreRules:
    data = _keys(data, {"vendor_title", "vendor_text", "bot_text", "bot_authors"}, "ignore_rules")

    def patterns(name: str) -> tuple[re.Pattern[str], ...]:
        try:
            return tuple(re.compile(p, re.IGNORECASE) for p in _strings(data[name], name))
        except re.error as exc:
            raise ConfigError(f"ignore_rules {name}: bad pattern: {exc}") from exc

    return IgnoreRules(patterns("vendor_title"), patterns("vendor_text"), patterns("bot_text"),
                       _strings(data["bot_authors"], "bot_authors"))


def parse_seeds(data: dict[str, Any]) -> Seeds:
    data = _keys(data, {"communities", "query_styles"}, "seeds")
    return Seeds(_strings(data["communities"], "communities"), _strings(data["query_styles"], "query_styles"))


def load_lens(lenses_dir: str | Path, name: str, weights: dict[str, float] | None = None) -> Lens:
    """`weights` replaces the rubric's weights of the same name (set in the interface)."""
    folder = Path(lenses_dir) / name

    def read(file: str) -> dict[str, Any]:
        path = folder / file
        try:
            with open(path, "rb") as fh:
                return tomllib.load(fh)
        except FileNotFoundError as exc:
            raise ConfigError(f"lens file not found: {path}") from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from exc

    rubric = read("rubric.toml")
    if weights and isinstance(rubric.get("weights"), dict):
        rubric["weights"].update({k: v for k, v in weights.items() if k in rubric["weights"]})
    return Lens(
        name=name,
        rubric=parse_rubric(rubric),
        ignore=parse_ignore_rules(read("ignore_rules.toml")),
        seeds=parse_seeds(read("seeds.toml")),
        prompts={p: load_prompt(lenses_dir, name, p) for p in PROMPTS},
    )
