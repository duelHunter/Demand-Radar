import copy
import itertools
import tomllib

import pytest

from demandradar.core.config import ConfigError
from demandradar.core.lens import load_lens, parse_ignore_rules, parse_rubric
from demandradar.stages.score import combine, demand_value, rank_ideas, validation_label

RUBRIC = load_lens("lenses", "chrome_extension").rubric
with open("lenses/chrome_extension/rubric.toml", "rb") as fh:
    RAW = tomllib.load(fh)
JUDGED = ["severity", "extension_suitability", "market", "competition", "mvp_feasibility"]


def add_idea(seed, voices, kinds=(), title="idea"):
    idea = seed.idea(title)
    for n in range(voices):
        seed.link(idea, seed.claim(seed.item(f"{title}{n}", author=f"{title}{n}"), kind="implicit_demand"))
    for k in kinds:
        # same thread and author as the first voice, so only payment evidence changes
        item = seed.conn.execute("SELECT id FROM items WHERE external_id = ?", (f"{title}0",)).fetchone()[0]
        seed.link(idea, seed.claim(item, kind=k, quote=k))
    return idea


def second_payer(seed, idea):
    item = seed.conn.execute("SELECT id FROM items ORDER BY id LIMIT 1").fetchone()[0]
    seed.link(idea, seed.claim(item, seed.comment(item, author="payer 2"), kind="wtp_direct"))


def judge(conn, idea, value, version="s1", names=JUDGED):
    for name in names:
        conn.execute("INSERT INTO scores (idea_id, criterion, value, rationale, scorer_version)"
                     " VALUES (?, ?, ?, 'why', ?)", (idea, name, value, version))


def test_weak_payment_evidence_never_lowers_a_score():
    values = dict.fromkeys(["severity", "repeated_demand"], 80.0)
    base, counted = combine(RUBRIC.weights, values)
    assert base == 80 and not counted
    assert combine(RUBRIC.weights, {**values, "willingness_to_pay": 45}) == (80, False)
    higher, counted = combine(RUBRIC.weights, {**values, "willingness_to_pay": 100})
    assert higher > 80 and counted


def test_payment_rule_holds_for_every_combination():
    for a, b, pay in itertools.product(range(0, 101, 20), range(0, 101, 20), RUBRIC.payment_values.values()):
        values = {"severity": a, "repeated_demand": b}
        assert combine(RUBRIC.weights, {**values, "willingness_to_pay": pay})[0] >= combine(RUBRIC.weights, values)[0]


def test_unjudged_criteria_are_left_out_and_marked(seed, conn):
    add_idea(seed, voices=3)
    s = rank_ideas(conn, RUBRIC)[0]
    assert s.total == 60 and s.provisional and s.coverage == 0.25         # demand only: 20 of 80
    by = {c.name: c for c in s.criteria}
    assert by["severity"].value is None and not by["severity"].counted
    assert by["willingness_to_pay"].value is None and "not penalised" in by["willingness_to_pay"].basis


def test_fully_judged_idea_uses_all_weights(seed, conn):
    idea = add_idea(seed, voices=8, kinds=["wtp_direct"])
    second_payer(seed, idea)
    judge(conn, idea, 50)
    s = rank_ideas(conn, RUBRIC)[0]
    assert not s.provisional and s.total == 70                            # (60*50 + 20*100 + 20*100) / 100


def test_judged_value_is_the_median_of_the_latest_version(seed, conn):
    idea = add_idea(seed, voices=1)
    judge(conn, idea, 0, version="old", names=["severity"])
    for v in (10, 90, 70):
        judge(conn, idea, v, version="new", names=["severity"])
    judge(conn, idea, 5, version="new", names=["willingness_to_pay", "repeated_demand"])  # computed; ignored
    by = {c.name: c.value for c in rank_ideas(conn, RUBRIC)[0].criteria}
    assert by["severity"] == 70 and by["repeated_demand"] == 20 and by["willingness_to_pay"] is None


@pytest.mark.parametrize("n,label,value", [(0, "Weak", 0), (2, "Weak", 40), (3, "Moderate", 60),
                                           (4, "Moderate", 60), (6, "Strong", 80), (50, "Strong", 100)])
def test_labels_and_demand_values(n, label, value):
    assert validation_label(RUBRIC, n) == label and demand_value(RUBRIC, n) == value


def test_one_payer_counts_no_more_than_a_paid_rival(seed, conn):
    idea = add_idea(seed, voices=1, kinds=["wtp_direct"])
    payment = lambda: next(c for c in rank_ideas(conn, RUBRIC)[0].criteria if c.name == "willingness_to_pay")
    assert payment().value == RUBRIC.payment_values["wtp_market"] and "two different people" in payment().basis
    second_payer(seed, idea)
    assert payment().value == 100 and "two different people" not in payment().basis


def test_payment_never_changes_the_label(seed, conn):
    second_payer(seed, add_idea(seed, voices=2, kinds=["wtp_direct", "wtp_spend"]))
    s = rank_ideas(conn, RUBRIC)[0]
    assert s.validation == "Weak" and s.payment_status == "proven"


def test_reweighting_reranks(seed, conn):
    a, b = add_idea(seed, 2, title="a"), add_idea(seed, 5, title="b")
    judge(conn, a, 90, names=["severity"])
    judge(conn, b, 10, names=["severity"])
    assert [s.idea_id for s in rank_ideas(conn, RUBRIC)] == [a, b]
    raw = copy.deepcopy(RAW)
    raw["weights"]["severity"] = 1
    assert [s.idea_id for s in rank_ideas(conn, parse_rubric(raw))] == [b, a]


@pytest.mark.parametrize("change", [
    lambda r: r["weights"].pop("repeated_demand"),
    lambda r: r["weights"].update(repeated_demand=0),
    lambda r: r["weights"].update(severity=-1),
    lambda r: r["demand"].update(points=[[3, 50], [1, 60]]),
    lambda r: r["payment"].pop("wtp_cost"),
    lambda r: r["validation"].update(moderate_from=2),
    lambda r: r.update(extra={}),
])
def test_bad_rubric_rejected(change):
    raw = copy.deepcopy(RAW)
    change(raw)
    with pytest.raises(ConfigError):
        parse_rubric(raw)


def test_bad_ignore_pattern_rejected():
    with pytest.raises(ConfigError, match="bad pattern"):
        parse_ignore_rules({"vendor_title": ["("], "vendor_text": [], "bot_text": [], "bot_authors": []})
