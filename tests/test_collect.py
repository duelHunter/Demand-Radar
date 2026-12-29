import json

import pytest

from demandradar.core.budget import Budget
from demandradar.core.config import CollectConfig
from demandradar.core.db import start_run
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.sources.base import CommentData, ItemData, SourceError, Thread
from demandradar.sources.fake import FakeSource
from demandradar.stages.collect import collect

LENS = load_lens("lenses", "chrome_extension")


def thread(n, title=None, community="chrome"):
    return Thread(ItemData("fake", f"x{n}", title=title or f"tab problem {n}", body="hand work", author_hash=f"a{n}",
                           community=community, engagement=1), (CommentData(f"c{n}", None, f"b{n}", "me too"),))


def ask(queries=(), read=(), stop=False):
    return {"queries": [{"query": q, "community": c} for q, c in queries], "read": list(read), "stop": stop}


def go(conn, llm, source, run_id=None, budget=None, **limits):
    run_id = run_id or start_run(conn, "t", "h")
    llm = MeteredLLM(llm, conn, budget or Budget())
    return run_id, collect(conn, llm, source, run_id=run_id, lens=LENS, model="m", limits=CollectConfig(**limits))


def loop_status(conn, run_id):
    return conn.execute("SELECT status FROM work_items WHERE run_id = ? AND key = 'loop'", (run_id,)).fetchone()[0]


def stored(conn):
    return {r["external_id"] for r in conn.execute("SELECT external_id FROM items")}


def test_search_then_read_then_stop(conn):
    src = FakeSource([thread(1), thread(2)])
    llm = FakeLLM([ask([("tab", "r/chrome")]), ask(read=["T1"], stop=True)])
    run_id, rep = go(conn, llm, src)
    assert (rep.searches, rep.threads_read, rep.failures) == (1, 1, 0)
    assert src.search_calls[0]["scope"] == "chrome"                       # "r/" removed
    assert stored(conn) == {"x1"} and loop_status(conn, run_id) == "done"
    second = llm.calls[1]["prompt"]
    assert 'chrome: "tab" -> found 2, new 2' in second and "T2 [chrome, 1 comments] tab problem 2" in second


def test_invalid_and_repeated_choices_are_ignored(conn):
    src = FakeSource([thread(1)])
    llm = FakeLLM([
        ask([("tab", ""), ("TAB", ""), ("  ", ""), ("tab", "bad name!")]),
        {"queries": ["junk", {"query": "tab", "community": ""}], "read": ["T1", "T1", "T9", 5, "x1"], "stop": False},
        ask(stop=True),
    ])
    _, rep = go(conn, llm, src)
    assert len(src.search_calls) == 1 and src.fetch_calls == ["x1"] and rep.failures == 0


def test_stops_searching_when_nothing_new_is_found(conn):
    src = FakeSource([])
    llm = FakeLLM(lambda p: ask([(f"q{len(p)}-{p.count('->')}", "")]))
    _, rep = go(conn, llm, src, max_poor_rounds=2)
    assert len(llm.calls) == 2 and "stopped finding" in rep.stopped_because


def test_limits_on_reads_queries_and_rounds(conn):
    src = FakeSource([thread(n) for n in range(10)])
    llm = FakeLLM(lambda p: ask([(f"tab problem {p.count('->') + i}", "") for i in range(5)] + [("tab", "")],
                                [f"T{n}" for n in range(1, 11)]))
    _, rep = go(conn, llm, src, queries_per_round=3, reads_per_round=2, max_threads=3, max_rounds=6)
    assert rep.threads_read == 3 and rep.stopped_because == "thread limit reached"
    assert len(src.search_calls) <= 3 * len(llm.calls)


def test_last_round_only_reads(conn):
    src = FakeSource([thread(n) for n in range(5)])
    llm = FakeLLM([ask([("tab", "")]), ask([("hand", "")], ["T1"])])
    _, rep = go(conn, llm, src, max_rounds=2)
    assert "SEARCHING IS CLOSED" in llm.calls[1]["prompt"]
    assert len(src.search_calls) == 1 and rep.threads_read == 1 and rep.stopped_because == "round limit reached"


@pytest.mark.parametrize("wanted", [1, 8, 30, 45])
def test_every_requested_discussion_can_be_read(conn, wanted):
    """Rounds follow from the number of discussions, so a higher limit really reads more."""
    src = FakeSource([thread(n) for n in range(60)])
    labels = [f"T{n}" for n in range(1, 61)]
    def model(p):
        unread = [t for t in labels if f"\n{t} [" in p]
        return ask([("tab", "")], unread[:8])
    _, rep = go(conn, FakeLLM(model), src, max_threads=wanted, search_limit=60, max_poor_rounds=99)
    assert rep.threads_read == wanted and rep.stopped_because == "thread limit reached"


def test_known_discussions_are_not_offered_again(conn):
    src = FakeSource([thread(1), thread(2)])
    go(conn, FakeLLM([ask([("tab", "")]), ask(read=["T1"], stop=True)]), src)
    llm = FakeLLM([ask([("tab", "")]), ask(stop=True)])
    go(conn, llm, src)
    assert "found 2, new 1" in llm.calls[1]["prompt"] and "tab problem 1" not in llm.calls[1]["prompt"]


def test_adverts_are_marked_and_flagged(conn):
    src = FakeSource([thread(1, title="I built a tab extension")])
    llm = FakeLLM([ask([("tab", "")]), ask(read=["T1"], stop=True)])
    go(conn, llm, src)
    assert "T1 (promo)" in llm.calls[1]["prompt"]
    assert conn.execute("SELECT flag FROM items").fetchone()[0] == "vendor"


class Flaky(FakeSource):
    """Fails for the given refs or queries until told otherwise."""

    def __init__(self, threads, bad=()):
        super().__init__(threads)
        self.bad = set(bad)

    def search(self, query, **kw):
        if query in self.bad:
            raise SourceError("503")
        return super().search(query, **kw)

    def fetch_thread(self, ref, *, limit=100):
        if ref in self.bad:
            raise SourceError("503")
        return super().fetch_thread(ref, limit=limit)


def test_failed_read_is_retried_on_resume_without_rerunning_the_loop(conn):
    src = Flaky([thread(1), thread(2)], bad=["x1"])
    run_id, rep = go(conn, FakeLLM([ask([("tab", "")]), ask(read=["T1", "T2"], stop=True)]), src)
    assert (rep.threads_read, rep.failures) == (1, 1) and stored(conn) == {"x2"}
    src.bad.clear()
    idle = FakeLLM(ask())
    _, rep = go(conn, idle, src, run_id=run_id)
    assert stored(conn) == {"x1", "x2"} and rep.threads_read == 1 and not idle.calls
    assert not conn.execute("SELECT 1 FROM work_items WHERE status != 'done'").fetchone()


def test_failed_search_reopens_the_loop_so_its_results_can_be_read(conn):
    src = Flaky([thread(1)], bad=["tab"])
    run_id, rep = go(conn, FakeLLM([ask([("tab", "")]), ask(stop=True)]), src)
    assert rep.failures == 1 and not stored(conn)
    src.bad.clear()
    go(conn, FakeLLM(ask(read=["T1"], stop=True)), src, run_id=run_id)
    assert stored(conn) == {"x1"} and loop_status(conn, run_id) == "done"


def test_budget_stop_is_pending_and_resume_restores_state(conn):
    src = FakeSource([thread(1), thread(2)])
    first = FakeLLM([ask([("tab", "")]), ask()], input_tokens=100)
    run_id, rep = go(conn, first, src, budget=Budget(max_input_tokens=50))
    assert rep.stopped_by_budget and loop_status(conn, run_id) == "pending"
    llm = FakeLLM(ask(read=["T2"], stop=True))
    go(conn, llm, src, run_id=run_id)
    assert '"tab" -> found 2, new 2' in llm.calls[0]["prompt"] and stored(conn) == {"x2"}
    assert loop_status(conn, run_id) == "done"


def test_stops_after_repeated_source_failures(conn):
    src = Flaky([], bad=[f"q{n}" for n in range(6)])
    run_id, rep = go(conn, FakeLLM(ask([(f"q{n}", "") for n in range(6)])), src)
    assert rep.failures == 3 and loop_status(conn, run_id) == "failed"


@pytest.mark.parametrize("answer", [LLMError("timeout"), {"nope": 1}])
def test_model_failure_is_recorded(conn, answer):
    run_id, rep = go(conn, FakeLLM(answer), FakeSource([]))
    assert loop_status(conn, run_id) == "failed" and rep.stopped_because


def test_work_keys_are_json(conn):
    go(conn, FakeLLM([ask([('say "hi"', "")]), ask(stop=True)]), FakeSource([]))
    keys = [r["key"] for r in conn.execute("SELECT key FROM work_items WHERE key != 'loop'")]
    assert [json.loads(k) for k in keys] == [["search", "", 'say "hi"']]
