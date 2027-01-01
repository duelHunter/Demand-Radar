import json

import pytest

from demandradar.core.budget import Budget
from demandradar.core.config import Config, ValidateConfig, from_dict
from demandradar.core.db import start_run
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.pipeline import run_stages
from demandradar.render.report import render_report
from demandradar.sources.base import CommentData, ItemData, SourceError, Thread
from demandradar.sources.fake import FakeSource
from conftest import checked
from demandradar.stages.validate import assess_ideas, gather_evidence
from demandradar.validators import VALIDATORS, Validator

LENS = load_lens("lenses", "chrome_extension")


def thread(ref, body="TabTool pricing hurts", comment="I pay $20 a month for TabTool"):
    return Thread(ItemData("fake", ref, title=f"TabTool {ref}", body=body, author_hash=f"op-{ref}", engagement=1),
                  (CommentData(f"c-{ref}", None, f"u-{ref}", comment),))


def idea_with(seed, voices=2, kinds=(), title="Tabs"):
    idea = seed.idea(title)
    for n in range(voices):
        seed.link(idea, seed.claim(seed.item(f"{title}{n}", author=f"{title}{n}", source="fake")))
    for k in kinds:
        seed.link(idea, seed.claim(seed.item(f"{title}-{k}", author=title, source="fake"), kind=k, quote=f"quote {k}"))
    seed.conn.commit()
    return idea


def model(queries=("TabTool pricing",), read=("T1",)):
    def answer(prompt):
        if "TASK: SEARCH" in prompt:
            return {"queries": [{"query": q, "community": ""} for q in queries]}
        return {"read": list(read)}
    return FakeLLM(answer)


def gather(conn, llm, source, run_id=None, budget=None, **limits):
    run_id = run_id or start_run(conn, "t", "h")
    return run_id, gather_evidence(conn, MeteredLLM(llm, conn, budget or Budget()), source, run_id=run_id,
                                   lens=LENS, model="m", limits=ValidateConfig(**limits))


def work(conn, run_id):
    return {r["key"]: r["status"] for r in
            conn.execute("SELECT * FROM work_items WHERE run_id = ? AND stage = 'validate'", (run_id,))}


# --- contract for every registered validator ---

@pytest.mark.parametrize("name", list(VALIDATORS))
def test_contract(name, seed, conn):
    v = VALIDATORS[name]
    assert isinstance(v, Validator) and v.name == name
    idea = idea_with(seed)
    run_id, rep = gather(conn, model(), FakeSource([thread("a")]))
    assert rep.gathered >= 1 and assess_ideas(conn, run_id=run_id, model="m") >= 1
    row = conn.execute("SELECT * FROM validations WHERE validator = ?", (name,)).fetchone()
    assert row["idea_id"] == idea and isinstance(json.loads(row["result"]), dict)


# --- wtp ---

def test_prompt_shows_tools_and_evidence_and_adverts_are_marked(seed, conn):
    idea_with(seed, kinds=["competitor_mention", "wtp_cost"])
    llm = model(read=())
    advert = Thread(ItemData("fake", "ad", title="I built a TabTool pricing app", body=""))
    gather(conn, llm, FakeSource([thread("a"), advert], ), None)
    search, choose = (c["prompt"] for c in llm.calls)
    assert "[competitor_mention] \"quote competitor_mention\"" in search and "[wtp_cost]" in search
    assert llm.calls[0]["system"] == LENS.prompts["wtp"] and "T1 [fake" in choose and "T2 (promo)" in choose


def test_limits_and_invalid_labels(seed, conn):
    idea_with(seed)
    src = FakeSource([thread(f"p{n}") for n in range(6)])
    llm = model(queries=["TabTool", "tabtool", "TabTool p1", "TabTool p2", "x"], read=["T9", 3, "T1", "T1", "T2", "T3"])
    _, rep = gather(conn, llm, src, queries_per_idea=2, reads_per_idea=2)
    assert [c["query"] for c in src.search_calls] == ["TabTool", "TabTool p1"]     # the repeat is dropped
    assert src.fetch_calls == ["p0", "p1"] and rep.threads_read == 2


def test_nothing_to_read_is_a_valid_result(seed, conn):
    idea = idea_with(seed)
    llm = model()
    run_id, rep = gather(conn, llm, FakeSource([]))
    assert rep.gathered == 1 and len(llm.calls) == 1                    # nothing to choose from, so not asked
    assess_ideas(conn, run_id=run_id, model="m")
    result = json.loads(conn.execute("SELECT result FROM validations").fetchone()[0])
    assert result["payment_status"] == "unproven" and result["strongest"] is None and result["claims"] == {}
    text = render_report(conn, LENS.rubric)
    assert "None found after 1 targeted search(es)" in text and "Searched for specifically on 1 of 1 ideas" in text
    assert conn.execute("SELECT payment_status FROM ideas WHERE id = ?", (idea,)).fetchone()[0] == "unproven"


def test_assess_reports_strongest_and_ignores_vendors(seed, conn):
    idea = idea_with(seed, kinds=["wtp_cost", "wtp_market"])
    vendor = seed.claim(seed.item("v", flag="vendor"), kind="wtp_direct")
    seed.link(idea, vendor)
    result = VALIDATORS["wtp"].assess(conn, idea, {})
    assert result["strongest"] == "wtp_market" and result["payment_status"] == "likely"
    assert set(result["claims"]) == {"wtp_market", "wtp_cost"}


# --- which ideas ---

def test_selection(seed, conn):
    proven = idea_with(seed, 3, ["wtp_direct"], "proven")
    seed.link(proven, seed.claim(seed.item("payer 2", author="payer 2", source="fake"), kind="wtp_direct"))
    lonely = idea_with(seed, 1, title="lonely")
    best, second, third = (idea_with(seed, n, title=f"i{n}") for n in (6, 5, 2))
    run_id, rep = gather(conn, model(), FakeSource([]), max_ideas=2)
    assert list(work(conn, run_id)) == [f"wtp:{best}", f"wtp:{second}"]
    assess_ideas(conn, run_id=run_id, model="m")
    _, rep = gather(conn, model(), FakeSource([]), run_id=run_id, max_ideas=2)
    assert rep.gathered == 0                                             # resuming does not widen the run
    later, _ = gather(conn, model(), FakeSource([]), max_ideas=9)
    assert list(work(conn, later)) == [f"wtp:{third}"]                   # recent, proven and lonely are skipped
    conn.execute("UPDATE validations SET created_at = '2000-01-01T00:00:00+00:00'")
    again, _ = gather(conn, model(), FakeSource([]), max_ideas=9)
    assert set(work(conn, again)) == {f"wtp:{i}" for i in (best, second, third)}
    assert not {f"wtp:{proven}", f"wtp:{lonely}"} & set(work(conn, again))


# --- failure, budget, resume ---

class Broken(FakeSource):
    def __init__(self, threads, search_ok=True, bad_refs=()):
        super().__init__(threads)
        self.search_ok, self.bad_refs = search_ok, set(bad_refs)

    def search(self, query, **kw):
        if not self.search_ok:
            raise SourceError("503")
        return super().search(query, **kw)

    def fetch_thread(self, ref, *, limit=100):
        if ref in self.bad_refs:
            raise SourceError("gone")
        return super().fetch_thread(ref, limit=limit)


def test_failed_search_is_never_reported_as_nothing_found(seed, conn):
    idea = idea_with(seed)
    src = Broken([], search_ok=False)
    run_id, rep = gather(conn, model(), src)
    assert rep.failed == 1 and work(conn, run_id) == {f"wtp:{idea}": "failed"}
    assert assess_ideas(conn, run_id=run_id, model="m") == 0
    assert "not searched for specifically yet" in render_report(conn, LENS.rubric)
    src.search_ok = True
    _, rep = gather(conn, model(), src, run_id=run_id)                  # resume tries it again
    assert rep.gathered == 1


def test_one_deleted_thread_does_not_block_but_all_failing_does(seed, conn):
    idea_with(seed)
    threads = [thread("a"), thread("b")]
    _, rep = gather(conn, model(queries=["TabTool"], read=["T1", "T2"]), Broken(threads, bad_refs=["a"]))
    assert (rep.gathered, rep.threads_read, rep.failed) == (1, 1, 0)
    conn.execute("DELETE FROM items WHERE external_id = 'b'")
    _, rep = gather(conn, model(queries=["TabTool"], read=["T1", "T2"]), Broken(threads, bad_refs=["a", "b"]))
    assert (rep.gathered, rep.failed) == (0, 1)


def test_stops_after_repeated_failures(seed, conn):
    for n in range(5):
        idea_with(seed, title=f"i{n}")
    llm = model()
    _, rep = gather(conn, llm, Broken([], search_ok=False))
    assert rep.failed == 3 and "in a row" in rep.stopped_because and len(llm.calls) == 3


@pytest.mark.parametrize("bad", [LLMError("timeout"), {"nope": 1}, {"queries": []}])
def test_bad_model_answers_fail_the_idea(seed, conn, bad):
    idea_with(seed)
    _, rep = gather(conn, FakeLLM(bad), FakeSource([]))
    assert rep.failed == 1


def test_budget_stop_keeps_finished_research(seed, conn):
    first, second = idea_with(seed, 3, title="a"), idea_with(seed, 2, title="b")
    run_id, rep = gather(conn, FakeLLM(model().responses, input_tokens=100), FakeSource([]),
                         budget=Budget(max_input_tokens=50))
    assert rep.stopped_because and work(conn, run_id) == {f"wtp:{first}": "pending"}
    llm = model()
    _, rep = gather(conn, llm, FakeSource([]), run_id=run_id)
    assert rep.gathered == 1 and rep.waiting == 2 and len(llm.calls) == 1       # the first is not redone
    assert assess_ideas(conn, run_id=run_id, model="m") == 2


def test_idea_merged_away_while_waiting(seed, conn):
    idea = idea_with(seed)
    run_id, _ = gather(conn, model(), FakeSource([]))
    conn.execute("DELETE FROM ideas WHERE id = ?", (idea,))
    assert assess_ideas(conn, run_id=run_id, model="m") == 0
    assert set(work(conn, run_id).values()) == {"done"}


# --- through the whole pipeline ---

def full_model(prompt):
    if check := checked(prompt, label="wtp_spend"):
        return check
    if prompt.startswith("ROUND"):
        return {"queries": [], "read": [], "stop": True}
    if prompt.startswith("IDEA:"):
        return model().responses(prompt)
    if prompt.startswith("Source:"):
        if "I pay $20 a month" not in prompt:
            return {"claims": []}
        label = prompt.split("[c", 1)[1].split("]", 1)[0]
        return {"claims": [{"source": f"c{label}", "quote": "I pay $20 a month for TabTool", "kind": "wtp_spend",
                            "speaker_role": "commenter", "buyer_type": "professional"}]}
    ids = [int(line.split()[1]) for line in prompt.splitlines() if line.startswith("claim ")]
    return {"new_ideas": [], "assignments": [{"claim": i, "idea": "I1"} for i in ids]}


def test_found_payment_evidence_changes_status_and_score(seed, conn):
    from demandradar.stages.score import rank_ideas
    idea = idea_with(seed, 2)
    before = rank_ideas(conn, LENS.rubric)[0]
    run_id = start_run(conn, "t", "h")
    said = []
    assert run_stages(conn, MeteredLLM(FakeLLM(full_model), conn, Budget()), FakeSource([thread("new")]), Config(),
                      LENS, run_id, said.append)
    after = rank_ideas(conn, LENS.rubric)[0]
    assert (before.payment_status, after.payment_status) == ("unproven", "likely") and after.total > before.total
    result = json.loads(conn.execute("SELECT result FROM validations WHERE idea_id = ?", (idea,)).fetchone()[0])
    assert result["strongest"] == "wtp_spend" and result["threads_read"] == 1
    text = render_report(conn, LENS.rubric)
    assert "I pay $20 a month for TabTool" in text and "Checked with 1 targeted search(es)" in text


def test_pipeline_marks_failed_validation_for_resume(seed, conn):
    idea_with(seed, 2)
    run_id = start_run(conn, "t", "h")
    src = Broken([thread("new")], search_ok=False)
    llm = MeteredLLM(FakeLLM(full_model), conn, Budget())
    assert not run_stages(conn, llm, src, Config(), LENS, run_id, lambda _: None)
    assert "did not finish: validate." in render_report(conn, LENS.rubric)
    src.search_ok = True
    assert run_stages(conn, llm, src, Config(), LENS, run_id, lambda _: None)
    assert "Incomplete run" not in render_report(conn, LENS.rubric)


def test_no_source_means_no_validation(seed, conn):
    idea_with(seed, 2)
    llm = FakeLLM(full_model)
    run_id = start_run(conn, "t", "h")
    run_stages(conn, llm, None, Config(), LENS, run_id, lambda _: None)
    assert not work(conn, run_id) and not any(c["stage"] == "validate" for c in llm.calls)


def test_example_has_no_cap_that_could_cut_a_run_short():
    from demandradar.core.config import BudgetConfig, load_config
    assert load_config("demandradar.example.toml").budget == BudgetConfig(None, None, None)
    assert from_dict({"validate": {"max_ideas": 1}}).validate.max_ideas == 1
