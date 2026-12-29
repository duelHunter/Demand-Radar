"""Researching one idea the user chose."""

import json
import re

import pytest

from conftest import checked
from demandradar.core import db
from demandradar.core.budget import Budget
from demandradar.core.config import from_dict
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.pipeline import run_focus
from demandradar.sources.base import CommentData, ItemData, SourceError, Thread
from demandradar.sources.fake import FakeSource
from demandradar.stages.focus import begin, notes_of

LENS = load_lens("lenses", "chrome_extension")


def thread(ref, title="Tabs lost again", created=None):
    return Thread(ItemData("fake", ref, title=f"{title} {ref}", body="I lose my tabs", author_hash=f"op-{ref}",
                           engagement=1, created_at=created),
                  (CommentData(f"c-{ref}", None, f"u-{ref}", "same here"),))


def model(queries=("Tabs",), read=None, relevant=True):
    """Every stage: proposes `queries`, reads all candidates unless told, one quote per discussion."""
    def answer(prompt):
        if check := checked(prompt):
            return check
        if "TASK: SEARCH" in prompt:
            return {"queries": [{"query": q, "community": ""} for q in queries]}
        if "TASK: CHOOSE" in prompt:
            return {"read": re.findall(r"^(T\d+)", prompt, re.M) if read is None else list(read)}
        if prompt.startswith("Source:"):
            return {"claims": [{"source": "post", "quote": "I lose my tabs", "kind": "explicit_demand",
                                "speaker_role": "asker", "buyer_type": "individual"}] if relevant else []}
        return {"new_ideas": [], "assignments": [{"claim": int(i), "idea": "I1"}
                                                 for i in re.findall(r"^claim (\d+)", prompt, re.M)]}
    return FakeLLM(answer)


@pytest.fixture
def idea(seed):
    """One discussion only, so an ordinary run would neither research nor review it."""
    seed.conn.execute("UPDATE runs SET lens = 'chrome_extension'")
    idea = seed.idea("Tab saver")
    seed.link(idea, seed.claim(seed.item("old", source="fake", author="first")))
    seed.conn.commit()
    return idea


def research(conn, llm, source, idea=None, run_id=None, budget=None, **limits):
    if run_id is None:
        run_id = db.start_run(conn, "chrome_extension", "h")
        begin(conn, run_id, idea)
    lines = []
    ok = run_focus(conn, MeteredLLM(llm, conn, budget or Budget()), source, from_dict({"focus": limits}), LENS,
                   run_id, lines.append)
    return run_id, ok, lines


def stages(conn, run_id):
    return {r["key"]: r["status"] for r in
            conn.execute("SELECT * FROM work_items WHERE run_id = ? AND stage = 'pipeline'", (run_id,))}


def prompts(llm, start):
    return [c["prompt"] for c in llm.calls if start in c["prompt"]]


def test_finds_reads_and_reviews_only_that_idea(conn, seed, idea):
    other = seed.idea("Popular")
    for n in range(3):
        seed.link(other, seed.claim(seed.item(f"o{n}", source="fake", author=f"o{n}")))
    conn.commit()
    llm, source = model(), FakeSource([thread("a"), thread("b"), thread("old")])
    run_id, ok, lines = research(conn, llm, source, idea)
    assert ok and set(stages(conn, run_id).values()) == {"done"}
    assert source.fetch_calls == ["a", "b"]                              # the stored one is not read again
    assert lines[-1] == "Tab saver: 3 independent discussions now, 1 before."
    reviewed = {r[0] for r in conn.execute("SELECT DISTINCT idea_id FROM scores")}
    assert reviewed == {idea}


def test_an_idea_with_one_discussion_is_reviewed_even_if_nothing_is_found(conn, idea):
    llm = model()
    run_id, ok, lines = research(conn, llm, FakeSource([]), idea)
    assert ok and lines[-1].endswith("1 independent discussion now, 1 before. No new independent support was found.")
    assert not prompts(llm, "TASK: CHOOSE") and len(prompts(llm, "REVIEW: ")) == 5


def test_pressing_again_repeats_no_search_discussion_or_review(conn, idea):
    source = FakeSource([thread("a")])
    research(conn, model(), source, idea)
    again = model(queries=("tabs", "lost again"), relevant=False)
    research(conn, again, source, idea)
    assert [c["query"] for c in source.search_calls] == ["Tabs", "lost again"]
    assert source.fetch_calls == ["a"]
    assert "- Tabs" in prompts(again, "TASK: SEARCH")[0] and not prompts(again, "REVIEW: ")


def test_limits_mixing_and_old_discussions(conn, idea):
    source = FakeSource([thread(f"a{n}", "Alpha") for n in range(4)] + [thread("b", "Beta")]
                        + [thread("ancient", "Alpha", "2015-01-01T00:00:00+00:00")])
    llm = model(queries=("Alpha", "Beta", "Gamma"))
    research(conn, llm, source, idea, queries=2, reads=2)
    assert [c["query"] for c in source.search_calls] == ["Alpha", "Beta"]
    assert source.fetch_calls == ["a0", "b"]                             # best hit of each search first
    assert "ancient" not in prompts(llm, "TASK: CHOOSE")[0]


class Flaky(FakeSource):
    broken = ()

    def fetch_thread(self, ref, **kw):
        if ref in self.broken:
            self.fetch_calls.append(ref)
            raise SourceError("503")
        return super().fetch_thread(ref, **kw)


def test_continue_reads_only_what_is_left(conn, idea):
    source = Flaky([thread("a"), thread("b")])
    source.broken = ("b",)
    llm = model()
    run_id, ok, _ = research(conn, llm, source, idea)
    assert not ok and stages(conn, run_id) == {"focus": "failed", "extract": "done", "cluster": "done", "review": "failed"}
    assert not prompts(llm, "REVIEW: ")
    source.broken, again = (), model()
    _, ok, lines = research(conn, again, source, run_id=run_id)
    assert ok and source.fetch_calls == ["a", "b", "b"] and len(source.search_calls) == 1
    assert not prompts(again, "TASK: ") and lines[-1].startswith("Tab saver: 3 independent discussions now, 1 before")


def test_a_discussion_that_never_loads_does_not_keep_the_run_open(conn, idea):
    source = Flaky([thread("a"), thread("b")])
    source.broken = ("b",)
    run_id, ok, _ = research(conn, model(), source, idea)
    assert not ok
    assert research(conn, model(), source, run_id=run_id)[1]


def test_a_stop_before_searching_is_continued_from_the_start(conn, idea):
    budget = Budget()
    budget.stop()
    source = FakeSource([thread("a")])
    run_id, ok, _ = research(conn, model(), source, idea, budget=budget)
    assert not ok and "chosen" not in notes_of(conn, run_id) and source.search_calls == []
    assert research(conn, model(), source, run_id=run_id)[1] and source.fetch_calls == ["a"]


def test_a_finished_search_needs_no_source_on_continue(conn, idea):
    def broken(prompt):
        if prompt.startswith("REVIEW"):
            raise LLMError("busy")
        return model().responses(prompt)

    run_id, ok, _ = research(conn, FakeLLM(broken), FakeSource([thread("a")]), idea)
    assert not ok and stages(conn, run_id)["focus"] == "done" and stages(conn, run_id)["review"] == "failed"
    assert research(conn, model(), None, run_id=run_id)[1]
    assert set(stages(conn, run_id).values()) == {"done"}


@pytest.mark.parametrize("reply", [{}, {"queries": "x"}, {"queries": []}])
def test_a_bad_answer_is_not_reported_as_nothing_found(conn, idea, reply):
    run_id, ok, _ = research(conn, FakeLLM(lambda p: checked(p) or reply), FakeSource([]), idea)
    assert not ok and "searches" not in json.dumps(notes_of(conn, run_id))
