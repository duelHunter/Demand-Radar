import pytest

from demandradar.core.invariants import (
    CitationError, add_claim, hash_author, independence, invalid_citations,
    quote_in_text, require_valid_citations,
)


# --- privacy ---

def test_hash_author_stable_case_insensitive_and_salted():
    assert hash_author("Bob", "s1") == hash_author(" bob ", "s1")
    assert hash_author("bob", "s1") != hash_author("bob", "s2")
    assert hash_author("bob", "s1") != hash_author("alice", "s1")
    assert "bob" not in hash_author("bob", "s1")


# --- quote check ---

@pytest.mark.parametrize("quote,text,ok", [
    ("I wish there was a tool", "Honestly, I wish there was a tool for this.", True),
    ("I wish  there was\na tool", "I wish there was a tool", True),       # whitespace runs
    ("i wish there was a tool", "I wish there was a tool", False),         # case matters
    ("I wish there were a tool", "I wish there was a tool", False),        # paraphrase
    ("", "anything", False),
    ("   ", "anything", False),
])
def test_quote_in_text(quote, text, ok):
    assert quote_in_text(quote, text) is ok


def test_add_claim_keeps_verified_item_quote(seed, conn):
    item = seed.item("i", body="I'd pay $10 a month for this")
    cid = add_claim(conn, item_id=item, comment_id=None, quote="I'd pay $10 a month",
                    kind="wtp_direct", extractor_version="v1")
    assert cid is not None
    assert conn.execute("SELECT kind FROM claims WHERE id=?", (cid,)).fetchone()["kind"] == "wtp_direct"


def test_add_claim_checks_the_cited_comment_not_the_item(seed, conn):
    item = seed.item("i", body="the item says apples")
    com = seed.comment(item, body="the comment says oranges")
    assert add_claim(conn, item_id=item, comment_id=com, quote="says oranges",
                     kind="explicit_demand", extractor_version="v1") is not None
    assert add_claim(conn, item_id=item, comment_id=com, quote="says apples",
                     kind="explicit_demand", extractor_version="v1") is None


def test_add_claim_drops_unverified_and_stores_nothing(seed, conn):
    item = seed.item("i", body="real text")
    assert add_claim(conn, item_id=item, comment_id=None, quote="invented text",
                     kind="explicit_demand", extractor_version="v1") is None
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 0


def test_add_claim_rejects_comment_from_other_item(seed, conn):
    a, b = seed.item("a"), seed.item("b")
    com = seed.comment(b, body="hello world")
    assert add_claim(conn, item_id=a, comment_id=com, quote="hello world",
                     kind="explicit_demand", extractor_version="v1") is None


def test_add_claim_unknown_item_dropped(conn):
    assert add_claim(conn, item_id=404, comment_id=None, quote="x",
                     kind="explicit_demand", extractor_version="v1") is None


# --- citation check ---

def test_citations(seed, conn):
    idea, other = seed.idea("a"), seed.idea("b")
    item = seed.item("i")
    mine, theirs = seed.claim(item), seed.claim(item)
    seed.link(idea, mine)
    seed.link(other, theirs)
    assert invalid_citations(conn, idea, [mine]) == set()
    assert invalid_citations(conn, idea, []) == set()
    assert invalid_citations(conn, idea, [mine, theirs, 9999]) == {theirs, 9999}
    require_valid_citations(conn, idea, [mine])
    with pytest.raises(CitationError) as e:
        require_valid_citations(conn, idea, [theirs])
    assert e.value.bad_ids == {theirs}


# --- independence ---

def test_independence_counts_distinct_threads_authors_sources(seed, conn):
    idea = seed.idea()
    t1 = seed.item("t1", author="op1")
    t2 = seed.item("t2", author="op2", source="hn")
    c1 = seed.comment(t1, author="u1")
    c2 = seed.comment(t1, author="u2")
    for claim in (seed.claim(t1, c1), seed.claim(t1, c2), seed.claim(t2)):
        seed.link(idea, claim)
    r = independence(conn, idea)
    assert (r.threads, r.authors, r.sources) == (2, 3, 2)
    assert r.independent_discussions == 2


def test_same_author_in_many_threads_is_one_voice(seed, conn):
    idea = seed.idea()
    for n in range(3):
        seed.link(idea, seed.claim(seed.item(f"t{n}", author="same")))
    r = independence(conn, idea)
    assert r.threads == 3 and r.authors == 1 and r.independent_discussions == 1


def test_many_authors_in_one_thread_is_one_discussion(seed, conn):
    idea = seed.idea()
    t = seed.item("t")
    for n in range(4):
        seed.link(idea, seed.claim(t, seed.comment(t, author=f"u{n}")))
    r = independence(conn, idea)
    assert r.threads == 1 and r.authors == 4 and r.independent_discussions == 1


def test_independence_ignores_contradicting_non_demand_and_flagged(seed, conn):
    idea = seed.idea()
    good = seed.item("good", author="a1")
    seed.link(idea, seed.claim(good))
    seed.link(idea, seed.claim(seed.item("c", author="a2"), kind="competitor_mention"))
    seed.link(idea, seed.claim(seed.item("k", author="a3"), kind="counter_evidence"))
    seed.link(idea, seed.claim(seed.item("n", author="a4")), stance="contradicts")
    seed.link(idea, seed.claim(seed.item("v", author="a5", flag="vendor")))
    seed.link(idea, seed.claim(seed.item("b", author="a6", flag="bot")))
    r = independence(conn, idea)
    assert (r.threads, r.authors, r.sources) == (1, 1, 1)


def test_wtp_claims_count_as_demand(seed, conn):
    idea = seed.idea()
    seed.link(idea, seed.claim(seed.item("w", author="w1"), kind="wtp_direct"))
    assert independence(conn, idea).independent_discussions == 1


def test_independence_empty_idea(seed, conn):
    r = independence(conn, seed.idea())
    assert (r.threads, r.authors, r.sources, r.independent_discussions) == (0, 0, 0, 0)
