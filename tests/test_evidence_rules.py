"""Titles count as evidence; sellers, bots and competitor prices do not count as demand."""

import pytest

from demandradar.core.budget import Budget
from demandradar.core.db import start_run
from demandradar.core.invariants import add_claim, hash_author, independence
from demandradar.core.db import get_or_create_salt
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM, MeteredLLM
from demandradar.sources.base import CommentData, ItemData, Thread
from demandradar.sources.flagging import classify, flag_item
from demandradar.sources.ingest import save_thread
from demandradar.stages.cluster import cluster_claims, payment_status_from_claims
from demandradar.stages.extract import build_item_prompts, extract_items

RULES = load_lens("lenses", "chrome_extension").ignore


def titled(conn, title, body=""):
    return conn.execute("INSERT INTO items (source, external_id, title, body, author_hash, fetched_at)"
                        " VALUES ('reddit', ?, ?, ?, 'op', 'now')", (title, title, body)).lastrowid


def raw(source, quote, kind="explicit_demand", role="asker"):
    return {"source": source, "quote": quote, "kind": kind, "speaker_role": role, "buyer_type": "unknown"}


def extract(conn, claims):
    return extract_items(conn, FakeLLM({"claims": claims}), run_id=start_run(conn, "t", "h"),
                         system_prompt="S", version="v", model="m")


# --- fix 1: titles ---

def test_demand_in_a_title_only_post_is_kept(conn):
    item = titled(conn, "Is there an extension that exports my tabs?")
    assert "[title]\nIs there an extension" in build_item_prompts(conn, item)[0]
    rep = extract(conn, [raw("title", "Is there an extension that exports my tabs?")])
    assert (rep.claims_kept, rep.claims_dropped) == (1, 0)


def test_quote_may_not_span_title_and_body_or_be_invented(conn):
    item = titled(conn, "Export my tabs", "to a spreadsheet please")
    kw = dict(item_id=item, comment_id=None, kind="explicit_demand", extractor_version="v")
    assert add_claim(conn, quote="Export my tabs to a spreadsheet", **kw) is None
    assert add_claim(conn, quote="Export my bookmarks", **kw) is None
    assert add_claim(conn, quote="Export my tabs", **kw) and add_claim(conn, quote="a spreadsheet", **kw)


# --- fix 2: sellers and bots ---

@pytest.mark.parametrize("title,text,expected", [
    ("I built a Chrome extension that exports tabs", "", "vendor"),
    ("We just launched our new tab manager app", "", "vendor"),
    ("Tabs", "I'm the founder of this extension, AMA", "vendor"),
    ("Tabs", "I am a bot, and this action was performed automatically.", "bot"),
    # real users who must not be flagged
    ("Is there an extension someone built for exporting tabs?", "", None),
    ("I made a spreadsheet to track my tabs by hand", "it takes hours", None),
    ("Need a tool for client files", "I'm the founder of a small accounting firm", None),
    ("The extension I use broke", "I use a coupon tool daily", None),
])
def test_ignore_rules(title, text, expected):
    assert classify(RULES, title=title, text=text, author_hash=None) == expected


def test_flagging_at_ingest_covers_comments_and_bot_accounts(conn):
    bot = hash_author("AutoModerator", get_or_create_salt(conn))
    item = save_thread(conn, Thread(ItemData("reddit", "x", title="Need a tab tool", body="help", author_hash="op"), (
        CommentData("c1", None, bot, "Read the rules"),
        CommentData("c2", None, "v", "Full disclosure: I built TabTool for this"),
        CommentData("c3", None, "u", "I need this too"),
    )))
    flag_item(conn, item, RULES)
    flags = {r["external_id"]: r["flag"] for r in conn.execute("SELECT * FROM comments")}
    assert flags == {"c1": "bot", "c2": "vendor", "c3": None}
    assert conn.execute("SELECT flag FROM items").fetchone()[0] is None
    assert "Read the rules" not in build_item_prompts(conn, item)[0]          # bots are not shown to the model


def test_vendor_speaker_only_yields_competitor_evidence(conn):
    titled(conn, "People really need TabTool, it is $9")
    rep = extract(conn, [raw("title", "People really need", role="vendor"),
                         raw("title", "it is $9", kind="wtp_market", role="vendor"),
                         raw("title", "TabTool", kind="competitor_mention", role="vendor")])
    assert (rep.claims_kept, rep.claims_dropped) == (1, 2)


def test_promotional_claims_never_count(seed, conn):
    idea = seed.idea()
    item = seed.item("a", author="u1")
    by_vendor = seed.claim(item, kind="wtp_direct")
    conn.execute("UPDATE claims SET role = 'vendor' WHERE id = ?", (by_vendor,))
    comment = seed.comment(seed.item("b", author="u2"), author="u3")
    conn.execute("UPDATE comments SET flag = 'vendor' WHERE id = ?", (comment,))
    in_flagged = seed.claim(conn.execute("SELECT item_id FROM comments").fetchone()[0], comment, kind="wtp_spend")
    for c in (by_vendor, in_flagged):
        seed.link(idea, c)
    assert independence(conn, idea).independent_discussions == 0
    assert payment_status_from_claims(conn, idea) == "unproven"


def test_unknown_commenter_is_not_credited_to_the_poster(seed, conn):
    idea, item = seed.idea(), seed.item("a", author="op")
    seed.link(idea, seed.claim(item, seed.comment(item, author=None)))
    assert independence(conn, idea).authors == 0


# --- fix 3: competitor prices ---

def test_market_price_cannot_create_an_idea_or_add_a_voice(seed, conn):
    demand = seed.claim(seed.item("d", author="u1"))
    price = seed.claim(seed.item("p", author="u2"), kind="wtp_market")
    llm = FakeLLM([
        {"new_ideas": [{"key": "N1", "title": "Tabs", "problem": "p"}],
         "assignments": [{"claim": demand, "idea": "N1"}, {"claim": price, "idea": "N1"}]},
        {"new_ideas": [{"key": "N2", "title": "Price", "problem": "p"}],
         "assignments": [{"claim": price, "idea": "I1"}]},
    ])
    rep = cluster_claims(conn, MeteredLLM(llm, conn, Budget()), run_id=seed.run_id, system_prompt="S", model="m")
    assert rep.ideas_created == 1
    assert f"claim {price} " not in llm.calls[0]["prompt"] and f"claim {price} " in llm.calls[1]["prompt"]
    assert independence(conn, 1).independent_discussions == 1
    assert payment_status_from_claims(conn, 1) == "likely"               # still a payment signal


def test_only_a_market_price_creates_nothing(seed, conn):
    price = seed.claim(seed.item("p"), kind="wtp_market")
    llm = FakeLLM({"new_ideas": [{"key": "N1", "title": "Price", "problem": "p"}],
                   "assignments": [{"claim": price, "idea": "N1"}]})
    rep = cluster_claims(conn, llm, run_id=seed.run_id, system_prompt="S", model="m")
    assert rep.ideas_created == 0
