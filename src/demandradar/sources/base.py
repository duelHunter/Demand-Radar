"""The one interface every source implements.

A source turns some external system (Reddit, a store, a forum) into the same few
shapes. Authors are always salted hashes by the time they reach these types.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


class SourceError(RuntimeError):
    """A source call failed or was refused. Recorded on the work item; `resume` retries."""


@dataclass(frozen=True)
class ItemData:
    source: str
    external_id: str
    url: str | None = None
    title: str | None = None
    author_hash: str | None = None
    created_at: str | None = None      # ISO 8601, UTC
    engagement: int | None = None      # discussion size, e.g. comment count
    body: str = ""
    community: str | None = None       # subreddit, store category, ...


@dataclass(frozen=True)
class CommentData:
    external_id: str
    parent_external_id: str | None     # None = top-level
    author_hash: str | None
    body: str
    score: int | None = None


@dataclass(frozen=True)
class SearchResult:
    items: tuple[ItemData, ...]
    after: str | None = None           # opaque cursor for the next page


@dataclass(frozen=True)
class Thread:
    item: ItemData
    comments: tuple[CommentData, ...] = ()
    hidden: int = 0                    # comments known to exist that could not be loaded
    retry: bool = False                # loading them failed, so another try may work
    problem: str = ""                  # why they could not be loaded


class Source(ABC):
    name: str

    @abstractmethod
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
        """Find items matching a query, optionally inside one community."""

    @abstractmethod
    def fetch_thread(self, ref: str, *, limit: int = 500) -> Thread:
        """Fetch one item with all its comments. `ref` is an external id, URL or permalink."""

    def recheck(self, ref: str) -> Thread | None:
        """Complete a discussion stored before hidden comments were tracked. None if the source
        no longer knows what it returned back then. Must not make a call unless one is needed."""
        return None
