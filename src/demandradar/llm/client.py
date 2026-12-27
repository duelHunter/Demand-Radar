"""LLM access behind one small interface.

Backends:
  ClaudeCodeLLM - runs the local `claude -p` (headless Claude Code) once per call, using the
                  user's existing Claude Code login. No API key needed.
  FakeLLM       - fixed or scripted JSON for offline tests.
A direct Anthropic API backend can be added later behind the same interface.

`MeteredLLM` wraps any backend with the budget and the `llm_calls` audit log, so stages
never touch either themselves.
"""

from __future__ import annotations

import glob
import hashlib
import json
import os
import shutil
import subprocess
import sqlite3
import tempfile
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from ..core.budget import Budget
from ..core.db import utcnow


class LLMError(RuntimeError):
    """A call failed or returned unusable output. The stage marks its work item failed."""


@dataclass(frozen=True)
class LLMResponse:
    data: Any                 # parsed JSON matching the requested schema
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


class LLM(Protocol):
    def complete_json(self, *, stage: str, model: str, system: str, prompt: str,
                      schema: dict[str, Any]) -> LLMResponse: ...


def prompt_hash(model: str, system: str, prompt: str, schema: dict[str, Any]) -> str:
    blob = json.dumps([model, system, prompt, schema], sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# --- Claude Code backend ---


def find_claude(configured: str | None) -> str | None:
    """Resolve the configured program path (`~` and wildcards allowed), or None to use PATH."""
    if not configured:
        return None
    matches = [p for p in glob.glob(os.path.expanduser(configured)) if os.path.isfile(p)]
    if not matches:
        raise LLMError(f"[llm] claude_binary matches no file: {configured}")
    return max(matches, key=os.path.getmtime)


class ClaudeCodeLLM:
    """One headless Claude Code run per call.

    Isolation: no tools, no skills or slash commands, no MCP servers, no saved session, no
    user/project settings, and a neutral working directory so no CLAUDE.md leaks into the
    prompt. The prompt goes in on stdin (no length or quoting limits).

    Usage counts against your Claude Code plan limits, and each call takes a few seconds.
    """

    def __init__(self, *, binary: str | None = None, timeout: float = 300.0,
                 runner: Callable[..., subprocess.CompletedProcess] = subprocess.run):
        self.binary = binary or shutil.which("claude")
        if not self.binary:
            raise LLMError("the `claude` command was not found; install Claude Code and log in")
        self.timeout = timeout
        self.runner = runner
        self._cwd = tempfile.mkdtemp(prefix="demandradar-llm-")

    def complete_json(self, *, stage: str, model: str, system: str, prompt: str,
                      schema: dict[str, Any]) -> LLMResponse:
        cmd = [
            self.binary, "-p", "--output-format", "json",
            "--model", model,
            "--system-prompt", system,
            "--json-schema", json.dumps(schema),
            "--tools", "",
            "--disable-slash-commands",
            "--strict-mcp-config",
            "--setting-sources", "",
            "--no-session-persistence",
        ]
        try:
            proc = self.runner(cmd, input=prompt, capture_output=True, text=True,
                               encoding="utf-8", timeout=self.timeout, cwd=self._cwd)
        except subprocess.TimeoutExpired as exc:
            raise LLMError(f"claude timed out after {self.timeout}s") from exc
        except OSError as exc:
            raise LLMError(f"could not run claude: {exc}") from exc
        return parse_claude_output(proc.stdout, proc.returncode, proc.stderr, model)


def parse_claude_output(stdout: str, returncode: int, stderr: str, model: str) -> LLMResponse:
    try:
        out = json.loads(stdout)
    except ValueError as exc:
        raise LLMError(f"claude returned non-JSON output (exit {returncode}): {(stderr or stdout)[:300]}") from exc
    if returncode != 0 or out.get("is_error"):
        raise LLMError(f"claude reported an error: {str(out.get('result') or stderr)[:300]}")
    data = out.get("structured_output")
    if data is None:
        raise LLMError("claude returned no structured output (schema not satisfied)")
    usage = out.get("usage") or {}
    return LLMResponse(
        data=data,
        model=model,
        input_tokens=int(usage.get("input_tokens", 0))
        + int(usage.get("cache_creation_input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0)),
        output_tokens=int(usage.get("output_tokens", 0)),
        cost_usd=float(out.get("total_cost_usd") or 0.0),
    )


# --- fake backend ---


class FakeLLM:
    """Returns canned data. `responses` is one value, a list (used in order, last repeats), or
    a callable(prompt) -> data. An Exception value is raised. Every call is recorded."""

    def __init__(self, responses: Any, *, input_tokens: int = 10, output_tokens: int = 5):
        self.responses = responses
        self.calls: list[dict[str, Any]] = []
        self._tokens = (input_tokens, output_tokens)

    def complete_json(self, *, stage: str, model: str, system: str, prompt: str,
                      schema: dict[str, Any]) -> LLMResponse:
        self.calls.append({"stage": stage, "model": model, "system": system, "prompt": prompt, "schema": schema})
        r = self.responses
        if callable(r):
            r = r(prompt)
        elif isinstance(r, list):
            r = r[min(len(self.calls) - 1, len(r) - 1)]
        if isinstance(r, Exception):
            raise r
        return LLMResponse(data=r, model=model, input_tokens=self._tokens[0], output_tokens=self._tokens[1])


# --- budget and audit wrapper ---


class MeteredLLM:
    def __init__(self, inner: LLM, conn: sqlite3.Connection, budget: Budget):
        self.inner, self.conn, self.budget = inner, conn, budget

    def complete_json(self, *, stage: str, model: str, system: str, prompt: str,
                      schema: dict[str, Any]) -> LLMResponse:
        self.budget.ensure_tokens()   # BudgetExceeded propagates so the stage can stop cleanly
        resp = self.inner.complete_json(stage=stage, model=model, system=system, prompt=prompt, schema=schema)
        self.budget.record_tokens(resp.input_tokens, resp.output_tokens)
        self.conn.execute(
            "INSERT INTO llm_calls (stage, model, prompt_hash, input_tokens, output_tokens, cost, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (stage, model, prompt_hash(model, system, prompt, schema),
             resp.input_tokens, resp.output_tokens, resp.cost_usd, utcnow()),
        )
        self.conn.commit()
        return resp
