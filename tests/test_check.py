"""The second look at who wrote a post and at payment quotes."""

from conftest import checked
from demandradar.core.lens import load_lens
from demandradar.core.models import PaymentStatus
from demandradar.llm.client import FakeLLM, LLMError
from demandradar.stages.check import CheckReport, check_payment, check_sellers
from demandradar.stages.cluster import payment_status_from_claims, refresh_idea
from demandradar.stages.score import rank_ideas

LENS = load_lens("lenses", "chrome_extension")


def run(check, conn, seed, llm):
    report = CheckReport()
    check(conn, llm, run_id=seed.run_id, lens=LENS, model="m", report=report)
    return report


def paying(seed, conn, quote="I pay $5", kind="wtp_spend"):
    idea, item = seed.idea(), seed.item("x", body=f"Well. {quote} a month.")
    claim = seed.claim(item, kind=kind, quote=quote)
    seed.link(idea, claim)
    refresh_idea(conn, idea)
    return idea, item, claim


def test_requests_under_a_sellers_post_stop_counting_as_demand(seed, conn):
    idea = seed.idea()
    ad, real = seed.item("ad", body="x" * 5_000 + " Full disclosure, I'm building this", author="s"), seed.item("real")
    invite = seed.comment(ad, "Invite please!")
    seed.link(idea, seed.claim(ad, invite, quote="Invite please!"))
    seed.link(idea, seed.claim(real))
    assert rank_ideas(conn, LENS.rubric)[0].independence.threads == 2
    llm = FakeLLM(lambda p: checked(p, sellers=[ad]))
    assert run(check_sellers, conn, seed, llm).sellers == 1
    assert rank_ideas(conn, LENS.rubric)[0].independence.threads == 1
    assert "I'm building this" in llm.calls[0]["prompt"] and len(llm.calls[0]["prompt"]) < 3_000    # the end is shown
    run(check_sellers, conn, seed, llm)
    assert len(llm.calls) == 1                                              # remembered, for both answers


def test_wrong_payment_label_is_corrected_and_the_idea_updated(seed, conn):
    idea, _, claim = paying(seed, conn)
    llm = FakeLLM(lambda p: checked(p, label="wtp_market"))
    assert run(check_payment, conn, seed, llm).corrected == 1
    assert payment_status_from_claims(conn, idea) == PaymentStatus.LIKELY
    assert conn.execute("SELECT payment_status FROM ideas").fetchone()[0] == "likely"
    assert "wtp_spend" not in llm.calls[0]["prompt"]                        # judged without seeing the first label
    run(check_payment, conn, seed, llm)
    assert len(llm.calls) == 1


def test_quote_without_payment_is_removed_but_recorded(seed, conn):
    idea, _, _ = paying(seed, conn, quote="Get a subscription")
    run(check_payment, conn, seed, FakeLLM(lambda p: checked(p, label="none")))
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0
    assert payment_status_from_claims(conn, idea) == PaymentStatus.UNPROVEN
    assert conn.execute("SELECT reason FROM work_items").fetchone()[0] == "wtp_spend -> none: Get a subscription"


def test_a_new_quote_that_reuses_a_removed_ones_id_is_checked(seed, conn):
    _, item, claim = paying(seed, conn)
    run(check_payment, conn, seed, FakeLLM(lambda p: checked(p, label="none")))
    assert seed.claim(item, kind="wtp_spend", quote="Well.") == claim
    llm = FakeLLM(checked)
    run(check_payment, conn, seed, llm)
    assert len(llm.calls) == 1


def test_failed_or_missing_answers_change_nothing_and_are_tried_again(seed, conn):
    idea, _, _ = paying(seed, conn)
    for bad in (LLMError("busy"), {"answers": []}, {"answers": [{"id": 1, "label": "rich"}, "x"]}, {"claims": []}):
        assert run(check_payment, conn, seed, FakeLLM(bad)).failed == 1
        assert conn.execute("SELECT kind FROM claims").fetchone()[0] == "wtp_spend"
        assert payment_status_from_claims(conn, idea) == PaymentStatus.LIKELY         # one person
    assert run(check_payment, conn, seed, FakeLLM(lambda p: checked(p, label="wtp_spend"))).failed == 0
    assert conn.execute("SELECT kind FROM claims").fetchone()[0] == "wtp_spend"


def test_answers_for_other_quotes_are_ignored(seed, conn):
    _, _, claim = paying(seed, conn)
    other = seed.claim(seed.item("y"), quote="q")
    answers = {"answers": [{"id": claim, "label": "wtp_spend"}, {"id": other, "label": "none"}]}
    run(check_payment, conn, seed, FakeLLM(answers))
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 2
