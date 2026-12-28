"""Per-run budgets for MCP calls and tokens.

Stages call `spend_mcp_call()` before each MCP call and `ensure_tokens()` before each
LLM call, then `record_tokens()` with the real usage afterwards. A stage catches
BudgetExceeded and stops cleanly, leaving a partial but usable database.
"""

from __future__ import annotations

from dataclasses import dataclass

from .config import BudgetConfig


class BudgetExceeded(RuntimeError):
    def __init__(self, resource: str, used: int, limit: int):
        super().__init__(f"{resource} budget reached ({used}/{limit})")
        self.resource = resource


class StopRequested(BudgetExceeded):
    """The user asked to stop. Stages handle it like a spent budget: finish cleanly, stay resumable."""

    def __init__(self) -> None:
        RuntimeError.__init__(self, "stopped by you")
        self.resource = "user"


@dataclass
class Budget:
    max_mcp_calls: int | None = None
    max_input_tokens: int | None = None
    max_output_tokens: int | None = None
    mcp_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    stopped: bool = False

    def stop(self) -> None:
        """Refuse any further call. Safe to use from another thread."""
        self.stopped = True

    def _check_stop(self) -> None:
        if self.stopped:
            raise StopRequested

    @classmethod
    def from_config(cls, cfg: BudgetConfig) -> "Budget":
        return cls(cfg.max_mcp_calls, cfg.max_input_tokens, cfg.max_output_tokens)

    def spend_mcp_call(self) -> None:
        """Reserve one MCP call. Raises, without counting, if the cap is already reached."""
        self._check_stop()
        if self.max_mcp_calls is not None and self.mcp_calls >= self.max_mcp_calls:
            raise BudgetExceeded("mcp_calls", self.mcp_calls, self.max_mcp_calls)
        self.mcp_calls += 1

    def ensure_tokens(self) -> None:
        """Call before an LLM call: refuses to start one once a token cap is reached."""
        self._check_stop()
        if self.max_input_tokens is not None and self.input_tokens >= self.max_input_tokens:
            raise BudgetExceeded("input_tokens", self.input_tokens, self.max_input_tokens)
        if self.max_output_tokens is not None and self.output_tokens >= self.max_output_tokens:
            raise BudgetExceeded("output_tokens", self.output_tokens, self.max_output_tokens)

    def record_tokens(self, input_tokens: int, output_tokens: int) -> None:
        """Add real usage after a call. Never raises; the next ensure_tokens() does."""
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
