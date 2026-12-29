"""Reddit source over the Reddit MCP server (`redditapis-mcp`).

Read-only by construction: only the tools in READ_TOOLS can be called, so the server's
write tools (comment, submit, vote, DM, ...) are unreachable from here.

A discussion is read with one normal call. Only when Reddit marks replies as hidden ("load more
comments", "continue this thread") is the expanded read used, which costs about $0.02 per call.
Comments that are missing without such a mark were removed or filtered; no read returns those.

Response parsing is deliberately tolerant (raw Reddit listings or flattened lists).
It is tested against fixtures; confirm it against live data with scripts/smoke_reddit.py.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Any, Callable

from ..core.budget import Budget
from ..core.config import CacheConfig
from ..core.db import get_or_create_salt
from .base import CommentData, ItemData, SearchResult, Source, SourceError, Thread
from .cache import Cache
from .gateway import Gateway, author_scrubber
from .mcp_client import ToolCaller

log = logging.getLogger(__name__)

READ_TOOLS = frozenset(
    {
        "reddit_search",
        "reddit_subreddit_posts",
        "reddit_post_comments",
        "reddit_post_comments_expanded",
        "reddit_subreddit_about",
        "reddit_search_communities",
    }
)

# Reply chains can be hundreds deep, and every reply is nested inside the one it answers.
sys.setrecursionlimit(max(sys.getrecursionlimit(), 20_000))

_DELETED = ("[deleted]", "[removed]", "[ Removed by Reddit ]")
_MAX_COMMENTS = 500                    # most a normal read returns; asking for more costs nothing extra
_OLD_LIMIT = 100                       # what earlier versions asked for
_BASE = "https://www.reddit.com"


# --- tolerant parsing helpers ---


def _unwrap(node: Any) -> Any:
    """Reddit wraps objects as {"kind": "t3", "data": {...}}. Return the inner dict."""
    if isinstance(node, dict) and isinstance(node.get("data"), dict) and "kind" in node:
        inner = dict(node["data"])
        inner.setdefault("kind", node["kind"])
        return inner
    return node


def _find_list(node: Any, pred: Callable[[dict], bool], depth: int = 0) -> list | None:
    if isinstance(node, list):
        if node and all(isinstance(x, dict) for x in node) and pred(_unwrap(node[0])):
            return node
        return None
    if isinstance(node, dict) and depth < 5:
        for value in node.values():
            found = _find_list(value, pred, depth + 1)
            if found is not None:
                return found
    return None


def _find_dict(node: Any, pred: Callable[[dict], bool], depth: int = 0) -> dict | None:
    if isinstance(node, dict):
        inner = _unwrap(node)
        if pred(inner):
            return inner
        if depth < 5:
            for value in node.values():
                found = _find_dict(value, pred, depth + 1)
                if found is not None:
                    return found
    elif isinstance(node, list) and depth < 5:
        for value in node:
            found = _find_dict(value, pred, depth + 1)
            if found is not None:
                return found
    return None


def _is_post(d: dict) -> bool:
    return "title" in d and "id" in d and "body" not in d


def _strip_prefix(value: Any, prefix: str) -> str:
    text = str(value)
    return text[len(prefix):] if text.startswith(prefix) else text


def _iso(ts: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(ts), timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _raise_if_error(response: Any, tool: str) -> None:
    if isinstance(response, dict) and response.get("error"):
        raise SourceError(f"reddit.{tool} returned an error: {str(response['error'])[:200]}")


def parse_post(raw: dict) -> ItemData:
    d = _unwrap(raw)
    permalink = d.get("permalink") or ""
    url = _BASE + permalink if permalink.startswith("/") else (permalink or d.get("url"))
    return ItemData(
        source="reddit",
        external_id=_strip_prefix(d["id"], "t3_"),
        url=url,
        title=d.get("title"),
        author_hash=d.get("author") if isinstance(d.get("author"), str) else None,
        created_at=_iso(d.get("created_utc")),
        engagement=_int(d.get("num_comments", d.get("comments"))),
        body=(d.get("selftext") or d.get("text") or ""),
        community=d.get("subreddit"),
    )


def parse_search(response: Any) -> SearchResult:
    _raise_if_error(response, "search")
    posts = _find_list(response, _is_post) or []
    items = tuple(parse_post(p) for p in posts)
    after = response.get("after") if isinstance(response, dict) else None
    if after is None and isinstance(response, dict) and isinstance(response.get("data"), dict):
        after = response["data"].get("after")
    return SearchResult(items=items, after=after if isinstance(after, str) else None)


def _hidden(node: Any) -> int:
    """How many comments the "load more" and "continue this thread" marks in a response stand for.
    A "continue" mark carries no count, so it counts as one."""
    if isinstance(node, list):
        return sum(_hidden(child) for child in node)
    if not isinstance(node, dict):
        return 0
    d = _unwrap(node)
    if d.get("kind") == "more":
        return max(_int(d.get("count")) or 0, len(d.get("children") or []), 1)
    return sum(_hidden(d[key]) for key in ("comments", "children", "replies", "data") if key in d)


def _walk_comments(node: Any, parent: str | None, out: dict[str, CommentData]) -> None:
    if isinstance(node, list):
        for child in node:
            _walk_comments(child, parent, out)
        return
    if not isinstance(node, dict):
        return
    d = _unwrap(node)
    if "body" in d and d.get("kind") != "more":
        cid = _strip_prefix(d.get("id", ""), "t1_")
        pid = d.get("parent_id")
        if isinstance(pid, str) and pid.startswith("t1_"):
            parent_id: str | None = pid[3:]
        elif isinstance(pid, str) and pid.startswith("t3_"):
            parent_id = None
        else:
            parent_id = parent
        if cid and d["body"] not in _DELETED and cid not in out:
            author = d.get("author")
            out[cid] = CommentData(
                external_id=cid,
                parent_external_id=parent_id,
                author_hash=author if isinstance(author, str) else None,
                body=d["body"],
                score=_int(d.get("score", d.get("upvotes"))),
            )
        _walk_comments(d.get("replies"), cid or parent, out)
        return
    for key in ("comments", "children", "replies", "data"):
        if key in d:
            _walk_comments(d[key], parent, out)


def parse_thread(response: Any) -> Thread:
    _raise_if_error(response, "post_comments")
    post = _find_dict(response, _is_post)
    if post is None:
        raise SourceError("reddit post not found in response")
    comments: dict[str, CommentData] = {}
    _walk_comments(response, None, comments)
    return Thread(item=parse_post(post), comments=tuple(comments.values()), hidden=_hidden(response))


def _expansion(response: Any) -> dict:
    found = response.get("expansion") if isinstance(response, dict) else None
    return found if isinstance(found, dict) else {}


def _progressed(response: Any) -> bool:
    e = _expansion(response)
    return e.get("complete") is True or bool(e.get("comments_added"))


# --- the source ---


class RedditSource(Source):
    name = "reddit"

    def __init__(self, gateway: Gateway, cache_cfg: CacheConfig | None = None):
        self.gateway = gateway
        self.cache_cfg = cache_cfg or CacheConfig()

    @classmethod
    def create(
        cls,
        conn: sqlite3.Connection,
        caller: ToolCaller,
        budget: Budget,
        cache_cfg: CacheConfig | None = None,
        *,
        refresh: bool = False,
    ) -> "RedditSource":
        gateway = Gateway(
            caller,
            Cache(conn),
            budget,
            source=cls.name,
            allowed_tools=READ_TOOLS,
            scrub=author_scrubber(get_or_create_salt(conn)),
            refresh=refresh,
        )
        return cls(gateway, cache_cfg)

    def search(
        self,
        query: str,
        *,
        scope: str | None = None,
        sort: str = "relevance",
        window: str = "year",
        limit: int = 25,
        after: str | None = None,
    ) -> SearchResult:
        response = self.gateway.call(
            "reddit_search",
            {
                "q": query,
                "subreddit": scope,
                "sort": sort,
                "t": window,
                "limit": max(1, min(100, limit)),
                "after": after,
            },
            ttl=self.cache_cfg.search_ttl,
        )
        return parse_search(response)

    @staticmethod
    def _read_params(ref: str, limit: int) -> dict[str, Any]:
        if ref.startswith(("http://", "https://")):
            ident = {"url": ref}
        elif ref.startswith("/"):
            ident = {"permalink": ref}
        else:
            ident = {"post_id": _strip_prefix(ref, "t3_")}
        return {**ident, "limit": max(1, min(_MAX_COMMENTS, limit)), "sort": "top"}

    def fetch_thread(self, ref: str, *, limit: int = _MAX_COMMENTS) -> Thread:
        thread = parse_thread(self.gateway.call("reddit_post_comments", self._read_params(ref, limit),
                                                ttl=self.cache_cfg.thread_ttl))
        return self._expand(thread) if thread.hidden else thread

    def recheck(self, ref: str) -> Thread | None:
        for limit in (_MAX_COMMENTS, _OLD_LIMIT):
            response = self.gateway.stored("reddit_post_comments", self._read_params(ref, limit))
            if response is not None:
                thread = parse_thread(response)
                return self.fetch_thread(ref) if thread.hidden else thread
        return None

    def _expand(self, thread: Thread) -> Thread:
        """Load the hidden replies, one expanded read after another until none are left or a read
        brings nothing new. A failure keeps what was read and asks for another try later, unless
        Reddit already said that no comments are left behind the remaining marks."""
        comments = {c.external_id: c for c in thread.comments}
        hidden, retry, problem = thread.hidden, False, ""
        left: int | None = None
        after: str | None = None
        seen: set[str] = set()
        while True:
            # A cursor keeps the first call's limit and order; sending them again is refused.
            how = {"after": after} if after else {"limit": _MAX_COMMENTS, "sort": "top"}
            try:
                response = self.gateway.call(
                    "reddit_post_comments_expanded", {"id": thread.item.external_id, **how},
                    ttl=self.cache_cfg.thread_ttl, keep=_progressed)
                _raise_if_error(response, "post_comments_expanded")
            except SourceError as exc:
                log.warning("hidden comments of %s could not be loaded: %s", thread.item.external_id, exc)
                retry, problem = left != 0, str(exc)[:200]
                break
            _walk_comments(response, None, comments)
            state = _expansion(response)
            if state.get("complete") is True:
                hidden = 0
                break
            left = _int(state.get("remaining_more_comments"))
            hidden = max(1, _hidden(response) if left is None else left)
            after = response.get("after") if isinstance(response, dict) else None
            if not isinstance(after, str) or after in seen or not _progressed(response):
                why = state.get("stopped_reason")
                retry = left != 0 and why not in (None, "call_cap", "budget")
                problem = f"Reddit returned nothing new ({why or 'no reason given'})"
                break
            seen.add(after)
        return Thread(thread.item, tuple(comments.values()), hidden=hidden, retry=retry, problem=problem)
