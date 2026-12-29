"""Every tool call a source makes goes through here.

The gateway enforces, in order: the read-only allowlist, the cache, the budget, the
call itself, author scrubbing, and storing the result. Because scrubbing happens
before the response is cached or returned, raw usernames never reach the database.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from ..core.budget import Budget
from ..core.invariants import hash_author
from .base import SourceError
from .cache import Cache, clean_params, make_key
from .mcp_client import ToolCaller

Scrubber = Callable[[Any], Any]


def author_scrubber(salt: str, keys: Iterable[str] = ("author", "author_fullname", "fullname")) -> Scrubber:
    """Replace usernames under the given keys with salted hashes, recursively.

    Deleted or empty authors become None (they are not a person we can count).
    """
    keyset = frozenset(keys)

    def scrub(node: Any) -> Any:
        if isinstance(node, dict):
            out = {}
            for k, v in node.items():
                if k in keyset and isinstance(v, str):
                    out[k] = None if v.strip() in ("", "[deleted]", "[removed]") else hash_author(v, salt)
                else:
                    out[k] = scrub(v)
            return out
        if isinstance(node, list):
            return [scrub(x) for x in node]
        return node

    return scrub


class Gateway:
    def __init__(
        self,
        caller: ToolCaller,
        cache: Cache,
        budget: Budget,
        *,
        source: str,
        allowed_tools: Iterable[str],
        scrub: Scrubber | None = None,
        refresh: bool = False,
    ):
        self.caller = caller
        self.cache = cache
        self.budget = budget
        self.source = source
        self.allowed = frozenset(allowed_tools)
        self.scrub = scrub
        self.refresh = refresh  # True = bypass the cache read; still stores the fresh result

    def stored(self, tool: str, params: dict[str, Any]) -> Any:
        """The last stored response, however old, or None. Never makes a call."""
        return self.cache.get(make_key(self.source, tool, clean_params(params)), any_age=True)[1]

    def call(self, tool: str, params: dict[str, Any], *, ttl: int,
             keep: Callable[[Any], bool] | None = None) -> Any:
        """`keep` decides whether a response is worth caching; a useless one must not block a retry."""
        if tool not in self.allowed:
            raise SourceError(f"tool {tool!r} is not allowed for source {self.source!r} (read-only allowlist)")
        params = clean_params(params)
        key = make_key(self.source, tool, params)
        if not self.refresh:
            hit, response = self.cache.get(key)
            if hit:
                return response
        self.budget.spend_mcp_call()  # BudgetExceeded propagates so the stage can stop cleanly
        try:
            response = self.caller.call_tool(tool, params)
        except Exception as exc:
            raise SourceError(f"{self.source}.{tool} failed: {exc}") from exc
        if self.scrub is not None:
            response = self.scrub(response)
        if keep is None or keep(response):
            self.cache.put(key, self.source, tool, params, response, ttl)
        return response
