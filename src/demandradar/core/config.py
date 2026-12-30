"""Typed configuration loaded from TOML. Unknown keys are errors, so typos surface early."""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ModelsConfig:
    """Model per role. Only LLM stages need one."""

    collect: str = "claude-sonnet-5-5"
    extract: str = "claude-haiku-5-5"
    cluster: str = "claude-sonnet-5-5"
    validate: str = "claude-sonnet-5-5"
    advocate: str = "claude-sonnet-5-5"
    skeptic: str = "claude-sonnet-5-5"
    scorer: str = "claude-sonnet-5-5"
    brief: str = "claude-sonnet-5-5"


@dataclass(frozen=True)
class BudgetConfig:
    """Optional hard caps per session. Off by default: how many discussions to read and ideas to
    check already bounds the work, and a separate cap only cuts a run off half way."""

    max_mcp_calls: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class CacheConfig:
    """TTLs in seconds. Placeholder values, to be tuned (open item in the spec)."""

    search_ttl: int = 86_400            # about 1 day
    thread_ttl: int = 21 * 86_400       # closed threads and comments: weeks


@dataclass(frozen=True)
class CollectConfig:
    """Bounds on the collect loop. `max_threads` is the one to change; the rest follow from it."""

    max_rounds: int | None = None       # None: as many as reading max_threads needs
    queries_per_round: int = 6
    reads_per_round: int = 8
    max_threads: int = 60               # threads read per run
    search_limit: int = 25              # results per search
    min_new_per_round: int = 3          # fewer new threads than this is a poor round
    max_poor_rounds: int = 2            # stop searching after this many poor rounds in a row

    @property
    def rounds(self) -> int:
        """The first round has nothing to read yet, and one is spare for rounds that read less."""
        return self.max_rounds or math.ceil(self.max_threads / self.reads_per_round) + 2


@dataclass(frozen=True)
class ValidateConfig:
    """Which ideas get targeted research, and how much each may use."""

    max_ideas: int = 10                 # best-ranked first, per run
    min_discussions: int = 2            # skip ideas with fewer independent discussions
    queries_per_idea: int = 3
    reads_per_idea: int = 4
    recheck_days: int = 30              # an idea checked more recently than this is skipped


@dataclass(frozen=True)
class ReviewConfig:
    """Which ideas the review panel judges. Each takes 2 + scorer_runs Claude calls."""

    max_ideas: int = 10                 # best evidence first, per run; finished reviews cost nothing
    min_discussions: int = 2            # fewer is enough only with proven payment
    scorer_runs: int = 3                # the median counts


@dataclass(frozen=True)
class FocusConfig:
    """How much researching one chosen idea may use: about queries + reads source calls."""

    queries: int = 6
    reads: int = 10
    max_age_days: int = 3 * 365         # older discussions say little about demand today


@dataclass(frozen=True)
class LLMConfig:
    """Where the `claude` program is. Empty means look on PATH. `~` and wildcards work; the
    newest match wins, so a path inside a versioned folder survives updates."""

    claude_binary: str | None = None
    timeout: float = 300.0


@dataclass(frozen=True)
class McpConfig:
    """How to reach a source's MCP server: either a command or a URL.

    Left empty until the user's own Reddit MCP is connected.
    """

    command: str | None = None
    args: tuple[str, ...] = ()
    url: str | None = None
    # Names of environment variables forwarded to the server process (e.g. an API key).
    # Secrets stay in the environment and never in this file.
    env_passthrough: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    db_path: str = "demandradar.db"
    lens: str = "chrome_extension"
    lenses_dir: str = "lenses"   # holds <lens>/*.toml and <lens>/prompts/*.md
    output_dir: str = "reports"
    models: ModelsConfig = field(default_factory=ModelsConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    cache: CacheConfig = field(default_factory=CacheConfig)
    collect: CollectConfig = field(default_factory=CollectConfig)
    validate: ValidateConfig = field(default_factory=ValidateConfig)
    review: ReviewConfig = field(default_factory=ReviewConfig)
    focus: FocusConfig = field(default_factory=FocusConfig)
    llm: LLMConfig = field(default_factory=LLMConfig)
    mcp: dict[str, McpConfig] = field(default_factory=dict)  # keyed by source name

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    def hash(self) -> str:
        """Stable hash of the whole config, stored on each run."""
        canonical = json.dumps(self.to_dict(), sort_keys=True, default=list)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _build(cls: type, data: dict[str, Any], where: str):
    known = {f.name for f in dataclasses.fields(cls)}
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"unknown key(s) in [{where}]: {', '.join(sorted(unknown))}")
    return cls(**data)


def from_dict(data: dict[str, Any]) -> Config:
    data = dict(data)
    kwargs: dict[str, Any] = {}
    for section, cls in (("models", ModelsConfig), ("budget", BudgetConfig), ("cache", CacheConfig),
                         ("collect", CollectConfig), ("validate", ValidateConfig),
                         ("review", ReviewConfig), ("focus", FocusConfig), ("llm", LLMConfig)):
        if section in data:
            kwargs[section] = _build(cls, data.pop(section), section)
    if "mcp" in data:
        mcp: dict[str, McpConfig] = {}
        for name, raw in data.pop("mcp").items():
            raw = dict(raw)
            for key in ("args", "env_passthrough"):
                if key in raw:
                    raw[key] = tuple(raw[key])
            cfg = _build(McpConfig, raw, f"mcp.{name}")
            if cfg.command and cfg.url:
                raise ConfigError(f"[mcp.{name}] set either command or url, not both")
            mcp[name] = cfg
        kwargs["mcp"] = mcp
    return _build(Config, {**data, **kwargs}, "top level")


def load_config(path: str | Path | None = None) -> Config:
    """Load a TOML config file, or return defaults when no path is given."""
    if path is None:
        return Config()
    with open(path, "rb") as fh:
        return from_dict(tomllib.load(fh))
