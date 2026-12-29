"""Offline fakes so the whole pipeline can run in tests with no network and no cost."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable

from .base import SearchResult, Source, SourceError, Thread


class FakeSource(Source):
    """A source backed by a fixed list of threads. Search is a case-insensitive substring match."""

    def __init__(self, threads: list[Thread], name: str = "fake"):
        self.name = name
        self.threads = {t.item.external_id: t for t in threads}
        self.search_calls: list[dict[str, Any]] = []
        self.fetch_calls: list[str] = []

    def search(self, query, *, scope=None, sort="relevance", window="year", limit=25, after=None):
        self.search_calls.append({"query": query, "scope": scope, "limit": limit, "after": after})
        needle = query.lower()
        hits = [
            t.item for t in self.threads.values()
            if needle in f"{t.item.title or ''} {t.item.body}".lower()
            and (scope is None or t.item.community == scope)
        ]
        return SearchResult(items=tuple(hits[:limit]))

    def fetch_thread(self, ref, *, limit=500):
        self.fetch_calls.append(ref)
        thread = self.threads.get(ref)
        if thread is None:
            raise SourceError(f"fake thread {ref!r} not found")
        return replace(thread, comments=thread.comments[:limit])


class FakeCaller:
    """A ToolCaller returning canned responses. A value may be data or a callable(args) -> data.

    Records every call. A response that is an Exception instance is raised.
    """

    def __init__(self, responses: dict[str, Any]):
        self.responses = responses
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name not in self.responses:
            raise KeyError(f"no canned response for {name}")
        value = self.responses[name]
        if callable(value):
            value = value(arguments)
        if isinstance(value, Exception):
            raise value
        return value
