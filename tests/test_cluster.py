import json

import pytest

from demandradar.core.budget import Budget
from demandradar.core.db import start_run
from demandradar.core.invariants import independence
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.stages.cluster import (
    buyer_type_from_claims, cluster_claims, merge_ideas, merged_ideas, payers, payment_status_from_claims, refresh_idea, unmerge_idea,
)


def run(conn, llm, **kw):
    run_id = start_run(conn, "t", "h")
    return cluster_claims(conn, MeteredLLM(llm, conn, kw.pop("budget", Budget())), run_id=run_id,
                          system_prompt="SYS", model="m", **kw)


def new_idea(key, title="Tab export", problem="People export tabs by hand."):
    return {"key": key, "title": title, "problem": problem}


def assign(claim, idea):
    return {"claim": claim, "idea": idea}


@pytest.fixture
def claims(seed):
    """Three demand claims from three authors, plus a competitor and a counter claim."""
    out = {}
    for n, kind in enumerate(["explicit_demand", "implicit_demand", "wtp_direct",
                              "competitor_mention", "counter_evidence"]):
        item = seed.item(f"t{n}", body="b", author=f"a{n}")
        out[kind] = seed.claim(item, kind=kind, quote=f"quote {kind}")
    return out


def links(conn):
    return {(r["claim_id"]): (r["idea_id"], r["stance"]) for r in conn.execute("SELECT * FROM idea_claims")}


def test_demand_claims_create_an_idea_and_compute_status(conn, claims):
    d = [claims["explicit_demand"], claims["implicit_demand"], claims["wtp_direct"]]
    llm = FakeLLM([
        {"new_ideas": [new_idea("N1")], "assignments": [assign(c, "N1") for c in d]},
        {"new_ideas": [], "assignments": []},
    ])
    rep = run(conn, llm)
    assert (rep.ideas_created, rep.claims_assigned) == (1, 3)
    idea = conn.execute("SELECT * FROM ideas").fetchone()
    assert idea["title"] == "Tab export" and idea["payment_status"] == "likely"   # one person would pay
    assert {v[0] for v in links(conn).values()} == {idea["id"]}


def test_prompt_lists_claims_and_whether_new_ideas_allowed(conn, claims):
    llm = FakeLLM({"new_ideas": [], "assignments": []})
    run(conn, llm)
    demand_prompt = llm.calls[0]["prompt"]
    assert "NEW IDEAS ARE ALLOWED" in demand_prompt and "(none yet)" in demand_prompt
    assert f"claim {claims['explicit_demand']} [explicit_demand]" in demand_prompt
    assert "competitor_mention" not in demand_prompt                    # other kinds go in pass 2
    assert "NOT ALLOWED" in llm.calls[1]["prompt"]


def test_second_pass_attaches_competitor_and_counter_evidence(conn, claims):
    pass2 = {"new_ideas": [], "assignments": [assign(claims["competitor_mention"], "I1"),
                                              assign(claims["counter_evidence"], "I1")]}
    pass1 = {"new_ideas": [new_idea("N1")], "assignments": [assign(claims["explicit_demand"], "N1")]}
    llm = FakeLLM([pass1, pass2])
    run(conn, llm)
    got = links(conn)
    assert got[claims["competitor_mention"]] == (1, "supports")
    assert got[claims["counter_evidence"]] == (1, "contradicts")        # stance computed from kind
    assert "I1: Tab export" in llm.calls[1]["prompt"]


def test_non_demand_claims_can_never_create_ideas(conn, claims):
    llm = FakeLLM([
        {"new_ideas": [], "assignments": []},
        {"new_ideas": [new_idea("N1")], "assignments": [assign(claims["competitor_mention"], "N1")]},
    ])
    rep = run(conn, llm)
    assert rep.ideas_created == 0 and conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 0
    assert links(conn) == {}


def test_invalid_assignments_are_ignored(conn, claims):
    c = claims["explicit_demand"]
    llm = FakeLLM([{"new_ideas": [new_idea("N1")], "assignments": [
        assign(99999, "N1"),              # claim not in batch
        assign(c, "I42"),                 # idea that does not exist
        assign(c, "N7"),                  # key never defined
        "garbage",
        assign(c, "N1"),                  # the one valid assignment
        assign(c, "N1"),                  # duplicate
    ]}, {"new_ideas": [], "assignments": []}])
    rep = run(conn, llm)
    assert rep.claims_assigned == 1 and len(links(conn)) == 1


def test_idea_with_no_valid_demand_claim_is_not_created(conn, claims):
    llm = FakeLLM([{"new_ideas": [new_idea("N1")], "assignments": []}, {"new_ideas": [], "assignments": []}])
    run(conn, llm)
    assert conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 0


def test_already_assigned_claims_are_not_reclustered(conn, claims):
    d = [claims["explicit_demand"], claims["implicit_demand"], claims["wtp_direct"]]
    first = FakeLLM({"new_ideas": [new_idea("N1")], "assignments": [assign(c, "N1") for c in d]})
    run(conn, first)
    again = FakeLLM({"new_ideas": [], "assignments": []})
    run(conn, again)
    stages = [c["prompt"] for c in again.calls]
    assert len(again.calls) == 1 and "NOT ALLOWED" in stages[0]          # only the leftover non-demand claims
    assert conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 1


def test_new_claims_join_existing_ideas_in_later_runs(conn, seed, claims):
    first = FakeLLM({"new_ideas": [new_idea("N1")], "assignments": [assign(claims["explicit_demand"], "N1")]})
    run(conn, first)
    later = seed.claim(seed.item("later", author="zz"), kind="implicit_demand", quote="later quote")
    second = FakeLLM({"new_ideas": [], "assignments": [assign(later, "I1")]})
    run(conn, second)
    assert links(conn)[later][0] == 1 and conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 1


def test_batches_split_by_size(conn, seed):
    ids = [seed.claim(seed.item(f"i{n}", author=f"a{n}"), kind="explicit_demand", quote=f"q{n}") for n in range(5)]
    llm = FakeLLM(lambda p: {"new_ideas": [], "assignments": []})
    run(conn, llm, batch_size=2)
    demand_calls = [c for c in llm.calls if "ALLOWED." in c["prompt"] and "NOT ALLOWED" not in c["prompt"]]
    assert len(demand_calls) == 3


def test_failed_batch_is_recorded_and_retried_next_run(conn, claims):
    rep = run(conn, FakeLLM(LLMError("timeout")))
    assert rep.batches_failed == 2 and conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 0
    assert {r["status"] for r in conn.execute("SELECT status FROM work_items WHERE stage='cluster'")} == {"failed"}
    good = FakeLLM({"new_ideas": [new_idea("N1")],
                    "assignments": [assign(claims["explicit_demand"], "N1")]})
    run(conn, good)
    assert conn.execute("SELECT COUNT(*) FROM ideas").fetchone()[0] == 1


def test_bad_response_shape_is_a_failed_batch(conn, claims):
    rep = run(conn, FakeLLM({"unexpected": True}))
    assert rep.batches_failed == 2


def test_budget_stop_leaves_partial_database(conn, claims):
    llm = FakeLLM({"new_ideas": [new_idea("N1")], "assignments": [assign(claims["explicit_demand"], "N1")]},
                  input_tokens=100)
    rep = run(conn, llm, budget=Budget(max_input_tokens=50), batch_size=1)
    assert rep.stopped_by_budget and rep.ideas_created == 1


# --- computed attributes ---

_counter = iter(range(10_000))


def make_idea(seed, kinds_buyers):
    idea = seed.idea()
    for kind, buyer in kinds_buyers:
        n = next(_counter)
        cid = seed.claim(seed.item(f"x{n}", author=f"u{n}"), kind=kind)
        seed.conn.execute("UPDATE claims SET buyer_type = ? WHERE id = ?", (buyer, cid))
        seed.link(idea, cid)
    return idea


@pytest.mark.parametrize("kinds,expected", [
    (["explicit_demand"], "unproven"),
    (["explicit_demand", "wtp_cost"], "likely"),
    (["explicit_demand", "wtp_market"], "likely"),
    (["explicit_demand", "wtp_spend", "wtp_cost"], "likely"),       # one person is not proof
    (["wtp_direct"], "likely"),
    (["wtp_direct", "wtp_spend"], "proven"),
    (["wtp_direct", "wtp_direct"], "proven"),
])
def test_payment_status_ladder(seed, conn, kinds, expected):
    idea = make_idea(seed, [(k, None) for k in kinds])
    assert payment_status_from_claims(conn, idea) == expected


def test_contradicting_claims_do_not_prove_payment(seed, conn):
    idea = seed.idea()
    cid = seed.claim(seed.item("c"), kind="wtp_direct")
    seed.link(idea, cid, stance="contradicts")
    assert payment_status_from_claims(conn, idea) == "unproven"


def test_one_person_repeating_it_or_an_unknown_author_does_not_prove_payment(seed, conn):
    idea = seed.idea()
    def say(ext, author, **kw):
        seed.link(idea, seed.claim(seed.item(ext, author=author, **kw), kind="wtp_direct"))
    say("one", "ann"), say("two", "ann"), say("three", None), say("four", None), say("ad", "seller", flag="vendor")
    assert payers(conn, idea) == 1 and payment_status_from_claims(conn, idea) == "likely"
    say("five", "bob")
    assert payers(conn, idea) == 2 and payment_status_from_claims(conn, idea) == "proven"


def test_buyer_type_majority_tie_and_absent(seed, conn):
    assert buyer_type_from_claims(conn, make_idea(seed, [("explicit_demand", "individual")] * 2
                                                  + [("explicit_demand", "business")])) == "individual"
    assert buyer_type_from_claims(conn, make_idea(seed, [("explicit_demand", "individual"),
                                                         ("explicit_demand", "business")])) is None
    assert buyer_type_from_claims(conn, make_idea(seed, [("explicit_demand", None)])) is None


def test_independence_still_computed_from_clustered_claims(conn, claims):
    d = [claims["explicit_demand"], claims["implicit_demand"], claims["wtp_direct"]]
    run(conn, FakeLLM({"new_ideas": [new_idea("N1")], "assignments": [assign(c, "N1") for c in d]}))
    r = independence(conn, 1)
    assert r.independent_discussions == 3          # three threads, three authors


# --- merge ---

def test_merge_moves_claims_records_override_and_persists(seed, conn):
    a, b = seed.idea("A"), seed.idea("B")
    ca = seed.claim(seed.item("a"), kind="explicit_demand")
    cb = seed.claim(seed.item("b"), kind="wtp_direct")
    seed.link(a, ca)
    seed.link(b, cb)
    merge_ideas(conn, a, b)
    assert conn.execute("SELECT COUNT(*) FROM ideas WHERE id = ?", (b,)).fetchone()[0] == 0
    assert {r["claim_id"] for r in conn.execute("SELECT * FROM idea_claims WHERE idea_id = ?", (a,))} == {ca, cb}
    idea = conn.execute("SELECT * FROM ideas WHERE id = ?", (a,)).fetchone()
    assert [(m["id"], m["title"]) for m in json.loads(idea["manual_override"])["merged"]] == [(b, "B")]
    assert idea["payment_status"] == "likely"
    with pytest.raises(ValueError):
        merge_ideas(conn, a, a)
    with pytest.raises(ValueError):
        merge_ideas(conn, a, 999)


def snapshot(conn):
    return ([tuple(r) for r in conn.execute("SELECT id, title, problem, payment_status, buyer_type FROM ideas ORDER BY id")],
            [tuple(r) for r in conn.execute("SELECT idea_id, claim_id, stance FROM idea_claims ORDER BY 1, 2")],
            [tuple(r) for r in conn.execute("SELECT id, idea_id FROM validations ORDER BY id")])


@pytest.fixture
def three(seed, conn):
    """Three ideas with evidence for and against, one shared quote, and a payment search on B."""
    ideas = [seed.idea(t) for t in "ABC"]
    for i in ideas:
        for n, kind in enumerate(["explicit_demand", "wtp_direct"]):
            seed.link(i, seed.claim(seed.item(f"{i}-{n}", author=f"{i}-{n}"), kind=kind))
        seed.link(i, seed.claim(seed.item(f"{i}-c"), kind="counter_evidence"), "contradicts")
    shared = seed.claim(seed.item("shared", author="s"))
    seed.link(ideas[0], shared), seed.link(ideas[1], shared)
    conn.execute("INSERT INTO validations (idea_id, validator, result, created_at) VALUES (?, 'wtp', '{}', 'now')", (ideas[1],))
    for i in ideas:
        refresh_idea(conn, i)
    conn.commit()
    return ideas


def test_merging_two_people_who_would_pay_proves_it_and_undo_restores_everything(three, conn):
    a, b, c = three
    before = snapshot(conn)
    merge_ideas(conn, a, b)
    assert conn.execute("SELECT payment_status FROM ideas WHERE id = ?", (a,)).fetchone()[0] == "proven"
    assert conn.execute("SELECT idea_id FROM validations").fetchone()[0] == a
    merge_ideas(conn, c, a)                                              # a merge into a merge
    assert [m["title"] for m in merged_ideas(conn, c)] == ["A"]
    assert unmerge_idea(conn, c) == a and [m["title"] for m in merged_ideas(conn, a)] == ["B"]
    assert unmerge_idea(conn, a) == b
    assert snapshot(conn) == before and not merged_ideas(conn, a)
    with pytest.raises(ValueError):
        unmerge_idea(conn, a)


def test_undo_after_the_id_was_reused_and_a_quote_was_removed(three, seed, conn):
    a, b, c = three
    merge_ideas(conn, a, c)
    new = seed.idea("New")
    assert new == c                                                      # SQLite gives a freed last id out again
    later = seed.claim(seed.item("later"))
    seed.link(a, later)
    gone = merged_ideas(conn, a)[0]["claims"][0]
    conn.execute("DELETE FROM claims WHERE id = ?", (gone,))
    back = unmerge_idea(conn, a)
    assert back not in (a, b, new) and conn.execute("SELECT title FROM ideas WHERE id = ?", (new,)).fetchone()[0] == "New"
    assert later in {r[0] for r in conn.execute("SELECT claim_id FROM idea_claims WHERE idea_id = ?", (a,))}
    assert conn.execute("SELECT COUNT(*) FROM idea_claims WHERE idea_id = ?", (back,)).fetchone()[0] == 2
