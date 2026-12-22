from datetime import datetime, timedelta, timezone

import pytest

from demandradar.core.budget import Budget, BudgetExceeded
from demandradar.sources.base import SourceError
from demandradar.sources.cache import Cache, make_key
from demandradar.sources.fake import FakeCaller
from demandradar.sources.gateway import Gateway, author_scrubber


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


# --- cache ---

def test_key_ignores_none_and_order():
    assert make_key("s", "t", {"a": 1, "b": None}) == make_key("s", "t", {"a": 1})
    assert make_key("s", "t", {"a": 1, "b": 2}) == make_key("s", "t", {"b": 2, "a": 1})
    assert make_key("s", "t", {"a": 1}) != make_key("s", "t", {"a": 2})
    assert make_key("s", "t", {"a": 1}) != make_key("s", "u", {"a": 1})
    assert make_key("s", "t", {"a": 1}) != make_key("z", "t", {"a": 1})


def test_cache_miss_hit_expiry(conn):
    clock = Clock()
    cache = Cache(conn, clock)
    assert cache.get("k") == (False, None)
    cache.put("k", "s", "t", {"a": 1}, {"v": [1, 2]}, ttl=100)
    assert cache.get("k") == (True, {"v": [1, 2]})
    clock.advance(99)
    assert cache.get("k")[0] is True
    clock.advance(1)                      # exactly at ttl: expired
    assert cache.get("k") == (False, None)


def test_cache_put_overwrites_and_ttl_zero_not_stored(conn):
    cache = Cache(conn, Clock())
    cache.put("k", "s", "t", {}, "old", ttl=10)
    cache.put("k", "s", "t", {}, "new", ttl=10)
    assert cache.get("k") == (True, "new")
    cache.put("z", "s", "t", {}, "x", ttl=0)
    assert cache.get("z") == (False, None)


def test_cache_can_cache_json_null(conn):
    cache = Cache(conn, Clock())
    cache.put("n", "s", "t", {}, None, ttl=10)
    assert cache.get("n") == (True, None)


def test_cache_persists_across_connections(tmp_path):
    from demandradar.core import db
    path = tmp_path / "c.db"
    c1 = db.connect(path)
    Cache(c1).put("k", "s", "t", {}, {"x": 1}, ttl=3600)
    c1.close()
    assert Cache(db.connect(path)).get("k") == (True, {"x": 1})


# --- gateway ---

def make_gateway(conn, responses, *, budget=None, refresh=False, scrub=None, allowed=("read",), clock=None):
    caller = FakeCaller(responses)
    gw = Gateway(caller, Cache(conn, clock or Clock()), budget or Budget(), source="s",
                 allowed_tools=allowed, scrub=scrub, refresh=refresh)
    return gw, caller


def test_second_identical_call_is_free(conn):
    budget = Budget(max_mcp_calls=10)
    gw, caller = make_gateway(conn, {"read": {"n": 1}}, budget=budget)
    assert gw.call("read", {"q": "a"}, ttl=60) == {"n": 1}
    assert gw.call("read", {"q": "a"}, ttl=60) == {"n": 1}
    assert len(caller.calls) == 1 and budget.mcp_calls == 1


def test_different_params_are_separate_calls(conn):
    gw, caller = make_gateway(conn, {"read": lambda a: {"q": a["q"]}})
    assert gw.call("read", {"q": "a"}, ttl=60) == {"q": "a"}
    assert gw.call("read", {"q": "b"}, ttl=60) == {"q": "b"}
    assert len(caller.calls) == 2


def test_expired_entry_calls_again(conn):
    clock = Clock()
    gw, caller = make_gateway(conn, {"read": 1}, clock=clock)
    gw.call("read", {}, ttl=10)
    clock.advance(11)
    gw.call("read", {}, ttl=10)
    assert len(caller.calls) == 2


def test_refresh_bypasses_cache_but_still_stores(conn):
    gw, caller = make_gateway(conn, {"read": 1})
    gw.call("read", {}, ttl=60)
    fresh, caller2 = make_gateway(conn, {"read": 2}, refresh=True)
    assert fresh.call("read", {}, ttl=60) == 2
    normal, caller3 = make_gateway(conn, {"read": 3})
    assert normal.call("read", {}, ttl=60) == 2 and caller3.calls == []


def test_disallowed_tool_never_reaches_the_server(conn):
    budget = Budget(max_mcp_calls=10)
    gw, caller = make_gateway(conn, {"read": 1, "write": 1}, budget=budget)
    with pytest.raises(SourceError, match="not allowed"):
        gw.call("write", {"text": "hi"}, ttl=60)
    assert caller.calls == [] and budget.mcp_calls == 0


def test_budget_cap_stops_before_calling(conn):
    budget = Budget(max_mcp_calls=1)
    gw, caller = make_gateway(conn, {"read": lambda a: a}, budget=budget)
    gw.call("read", {"q": 1}, ttl=60)
    with pytest.raises(BudgetExceeded):
        gw.call("read", {"q": 2}, ttl=60)
    assert len(caller.calls) == 1
    assert gw.call("read", {"q": 1}, ttl=60) == {"q": 1}   # cache hits still work at the cap


def test_failed_call_raises_sourceerror_and_is_not_cached(conn):
    gw, caller = make_gateway(conn, {"read": RuntimeError("upstream 500")})
    with pytest.raises(SourceError, match="upstream 500"):
        gw.call("read", {}, ttl=60)
    caller.responses["read"] = "recovered"
    assert gw.call("read", {}, ttl=60) == "recovered"       # resume path: retried, not stuck
    assert conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0] == 1


# --- privacy: scrubbing happens before caching ---

def test_scrubber_hashes_nested_authors_and_nulls_deleted():
    scrub = author_scrubber("salt")
    out = scrub({"author": "spez", "n": [{"author": "[deleted]"}, {"deep": {"author": "kn0thing"}}], "title": "spez"})
    assert out["author"] != "spez" and len(out["author"]) == 16
    assert out["n"][0]["author"] is None
    assert out["n"][1]["deep"]["author"] != "kn0thing"
    assert out["title"] == "spez"                      # only author keys are touched
    assert scrub({"author": "SPEZ"})["author"] == out["author"]   # stable, case-insensitive


def test_cached_archive_never_contains_usernames(conn):
    response = {"posts": [{"id": "a", "author": "spez", "title": "t"}]}
    gw, _ = make_gateway(conn, {"read": response}, scrub=author_scrubber("salt"))
    returned = gw.call("read", {}, ttl=60)
    stored = conn.execute("SELECT response_json FROM cache").fetchone()[0]
    assert "spez" not in stored and "spez" not in str(returned)
