"""The review panel: which ideas it takes, the rules on citations, and how scores are used."""

import pytest

from conftest import checked
from demandradar.core.budget import Budget
from demandradar.core.config import ModelsConfig, ReviewConfig
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.render.evidence import idea_review
from demandradar.render.report import render_report
from demandradar.stages.review import build_brief, review_ideas, review_is_current
from demandradar.stages.score import rank_ideas

LENS = load_lens("lenses", "chrome_extension")


def add(seed, title, discussions, kind="implicit_demand"):
    idea = seed.idea(title)
    for n in range(discussions):
        seed.link(idea, seed.claim(seed.item(f"{title}{n}", author=f"{title}{n}"), kind=kind, quote=f"{title} {n}"))
    return idea


def review(conn, seed, llm, run_id=None, **limits):
    conn.commit()                    # as in a real run, where earlier stages have saved their work
    return review_ideas(conn, llm, run_id=run_id or seed.run_id, lens=LENS, models=ModelsConfig(),
                        limits=ReviewConfig(**limits))


def new_run(conn):
    return conn.execute("INSERT INTO runs (lens, started_at, config_hash) VALUES ('t', 'n', 'h')").lastrowid


def test_five_calls_make_a_full_score_with_arguments(seed, conn):
    idea = add(seed, "tabs", 3)
    llm = FakeLLM(checked)
    assert review(conn, seed, llm).reviewed == 1 and len(llm.calls) == 5
    s = rank_ideas(conn, LENS.rubric)[0]
    assert not s.provisional and s.total == 60 and not s.unsettled
    sides = idea_review(conn, idea)
    assert set(sides) == {"advocate", "skeptic"} and sides["advocate"].points[0].claim_ids
    # The judge sees both arguments, in alternating order, and never the score or rank.
    judge = [c["prompt"] for c in llm.calls[2:]]
    first = [p.index("ARGUMENT FOR") < p.index("ARGUMENT AGAINST") for p in judge]
    assert first == [True, False, True] and all("score" not in p.lower().replace("scorer", "") for p in judge)


def test_repeated_only_when_the_evidence_changes(seed, conn):
    idea = add(seed, "tabs", 2)
    llm = FakeLLM(checked)
    review(conn, seed, llm)
    assert review(conn, seed, llm, new_run(conn)).reviewed == 0 and len(llm.calls) == 5
    seed.link(idea, seed.claim(seed.item("more", author="z"), quote="new voice"))
    assert review(conn, seed, llm, new_run(conn)).reviewed == 1 and len(llm.calls) == 10
    assert conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0] == 15            # replaced, not added
    assert conn.execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 2


def test_choice_limit_and_order(seed, conn):
    big, paid = add(seed, "big", 5), add(seed, "paid", 1, kind="wtp_direct")
    place = conn.execute("SELECT id FROM items WHERE external_id = 'paid0'").fetchone()[0]
    seed.link(paid, seed.claim(place, seed.comment(place, author="another"), kind="wtp_direct"))
    add(seed, "small", 1)
    llm = FakeLLM(checked)
    r = review(conn, seed, llm, max_ideas=1)
    assert (r.reviewed, r.left) == (1, 1)
    assert review(conn, seed, llm, max_ideas=1).reviewed == 0                         # Continue does not widen the run
    assert [s.idea_id for s in rank_ideas(conn, LENS.rubric)][0] == big
    r = review(conn, seed, llm, new_run(conn), max_ideas=1)
    assert (r.reviewed, r.left) == (1, 0) and idea_review(conn, paid)                 # one discussion, but proven payment
    assert conn.execute("SELECT COUNT(DISTINCT idea_id) FROM scores").fetchone()[0] == 2


def test_reviewed_ideas_come_before_provisional_ones(seed, conn):
    low, waiting = add(seed, "low", 3), add(seed, "waiting", 2)

    def harsh(prompt):
        data = checked(prompt)
        for s in data.get("scores", []):
            s["value"] = 0
        return data
    review(conn, seed, FakeLLM(harsh), max_ideas=1)
    ranked = rank_ideas(conn, LENS.rubric)
    assert [s.idea_id for s in ranked] == [low, waiting] and ranked[0].total < ranked[1].total


@pytest.mark.parametrize("bad", [
    {"points": [{"text": "Invented.", "claims": [9999]}], "verdict": "v"},
    {"points": [{"text": "No quote.", "claims": []}], "verdict": "v"},
    {"points": [{"text": "See C9999.", "claims": [1]}], "verdict": "v"},
    {"points": [], "verdict": "v"},
])
def test_bad_citation_is_redone_once_then_rejected(seed, conn, bad):
    idea = add(seed, "tabs", 2)
    llm = FakeLLM(bad)
    r = review(conn, seed, llm)
    assert r.failed == 1 and len(llm.calls) == 2 and "was rejected" in llm.calls[1]["prompt"]
    assert idea_review(conn, idea) is None and rank_ideas(conn, LENS.rubric)[0].provisional

    answers = iter([bad])
    assert review(conn, seed, FakeLLM(lambda p: next(answers, None) or checked(p))).reviewed == 1


def test_quote_of_another_idea_cannot_be_cited(seed, conn):
    add(seed, "tabs", 3)
    foreign = seed.claim(seed.item("other"), quote="other")
    r = review(conn, seed, FakeLLM({"points": [{"text": "x", "claims": [foreign]}], "verdict": "v"}))
    assert r.failed == 1


@pytest.mark.parametrize("change", [
    lambda s: s.pop(), lambda s: s[0].update(value=101), lambda s: s[0].update(value=True),
    lambda s: s[0].update(criterion="repeated_demand"), lambda s: s.append(dict(s[0])),
])
def test_unusable_scores_are_rejected(seed, conn, change):
    add(seed, "tabs", 2)

    def model(prompt):
        data = checked(prompt)
        if "scores" in data:
            change(data["scores"])
        return data
    assert review(conn, seed, FakeLLM(model)).failed == 1
    assert conn.execute("SELECT (SELECT COUNT(*) FROM scores) + (SELECT COUNT(*) FROM reviews)").fetchone()[0] == 0


def test_median_counts_and_disagreement_is_shown(seed, conn):
    add(seed, "tabs", 2)
    values = iter((20, 90, 70))

    def model(prompt):
        data = checked(prompt)
        if "scores" in data:
            value = next(values)
            data["scores"][0].update(value=value, rationale=f"Because {value}.")
        return data
    review(conn, seed, FakeLLM(model))
    s = rank_ideas(conn, LENS.rubric)[0]
    severity = next(c for c in s.criteria if c.name == "severity")
    assert severity.value == 70 and s.unsettled == ("severity",)
    assert severity.basis.startswith("Because 70.") and "from 20 to 90" in severity.basis


def test_failure_keeps_the_old_review_and_stopping_ends_cleanly(seed, conn):
    idea = add(seed, "tabs", 2)
    review(conn, seed, FakeLLM(checked))
    seed.link(idea, seed.claim(seed.item("more", author="z"), quote="new"))
    run = new_run(conn)
    assert review(conn, seed, FakeLLM(LLMError("busy")), run).failed == 1 and idea_review(conn, idea)
    stopped = Budget()
    stopped.stop()
    assert "stopped by you" in review(conn, seed, MeteredLLM(FakeLLM(checked), conn, stopped), run).stopped_because
    assert review(conn, seed, FakeLLM(checked), run).reviewed == 1


def test_brief_spreads_quotes_over_discussions_and_leaves_sellers_out(seed, conn):
    idea = seed.idea("tabs")
    long, short, ad = seed.item("long"), seed.item("short", author="b"), seed.item("ad", flag="vendor")
    conn.execute("UPDATE items SET url = 'https://e.com/' || external_id")
    for n in range(60):
        seed.link(idea, seed.claim(long, quote=f"long {n}"))
    seed.link(idea, seed.claim(short, quote="short one"))
    seed.link(idea, seed.claim(ad, quote="buy mine"))
    brief = build_brief(conn, rank_ideas(conn, LENS.rubric)[0])
    assert '"short one"' in brief.text and "30 of 61 shown" in brief.text and "buy mine" not in brief.text
    assert len(brief.claim_ids) == 30


def test_removed_quote_is_not_listed_and_usernames_are_masked(seed, conn):
    idea = add(seed, "tabs", 2)

    def model(prompt):
        data = checked(prompt)
        if "points" in data:
            data["points"][0]["text"] = "u/some_person wants <b>this</b>."
        return data
    review(conn, seed, FakeLLM(model))
    text = render_report(conn, LENS.rubric)
    assert "some_person" not in text and "<b>" not in text
    conn.execute("DELETE FROM claims WHERE id = ?", (idea_review(conn, idea)["advocate"].points[0].claim_ids[0],))
    assert idea_review(conn, idea)["advocate"].points[0].claim_ids == ()


def test_one_review_outside_a_run_leaves_the_runs_alone(seed, conn):
    idea = add(seed, "alone", 1)
    conn.commit()
    now = lambda: review_is_current(conn, rank_ideas(conn, LENS.rubric)[0], LENS, ReviewConfig().scorer_runs)
    assert not now()
    done = review_ideas(conn, FakeLLM(checked), run_id=None, lens=LENS, models=ModelsConfig(), limits=ReviewConfig(), only=idea)
    assert done.reviewed == 1 and now() and not conn.in_transaction
    assert conn.execute("SELECT COUNT(*) FROM work_items").fetchone()[0] == 0
    seed.link(idea, seed.claim(seed.item("more", author="z")))
    assert not now()
