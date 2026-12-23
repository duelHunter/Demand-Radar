import pytest

from demandradar.core.budget import Budget
from demandradar.core.db import start_run
from demandradar.llm.client import FakeLLM, LLMError, MeteredLLM
from demandradar.stages.extract import (
    MAX_PROMPT_CHARS, build_item_prompt, extract_items,
)

BODY = "I spend hours exporting my tabs by hand. Is there any tool for this?"


@pytest.fixture
def thread(seed, conn):
    item = conn.execute(
        "INSERT INTO items (source, external_id, title, body, fetched_at, community)"
        " VALUES ('reddit', 't1', 'Tab export help', ?, 'now', 'chrome')", (BODY,)).lastrowid
    c1 = conn.execute("INSERT INTO comments (item_id, external_id, body, score) VALUES (?, 'c1', ?, 10)",
                      (item, "I'd pay $5 a month for that.")).lastrowid
    c2 = conn.execute("INSERT INTO comments (item_id, external_id, body, score, parent_id) VALUES (?, 'c2', ?, 2, ?)",
                      (item, "Try OneTab, it works fine for me.", c1)).lastrowid
    conn.commit()
    return item, c1, c2


def claim(source, quote, kind="explicit_demand", role="commenter", buyer="unknown"):
    return {"source": source, "quote": quote, "kind": kind, "speaker_role": role, "buyer_type": buyer}


def run(conn, llm, **kw):
    run_id = start_run(conn, "t", "h")
    return extract_items(conn, MeteredLLM(llm, conn, kw.pop("budget", Budget())), run_id=run_id,
                         system_prompt="SYS", version="p-1", model="m", **kw)


def test_prompt_labels_and_orders_comments(conn, thread):
    item, c1, c2 = thread
    prompt = build_item_prompt(conn, item)
    assert "[post]" in prompt and BODY in prompt and "reddit / chrome" in prompt
    assert prompt.index(f"[c{c1}]") < prompt.index(f"[c{c2}]")          # higher score first
    assert f"(reply to c{c1})" in prompt


def test_prompt_is_capped(seed, conn):
    item = seed.item("big", body="x" * 20_000)
    for i in range(60):
        seed.comment(item, body="y" * 1400)
    assert len(build_item_prompt(conn, item)) <= MAX_PROMPT_CHARS + 1_600


def test_empty_item_has_no_prompt(seed, conn):
    assert build_item_prompt(conn, seed.item("e", body="")) is None
    assert build_item_prompt(conn, 999) is None


def test_verified_claims_are_stored_with_fields(conn, thread):
    item, c1, _ = thread
    llm = FakeLLM({"claims": [
        claim("post", "Is there any tool for this?", role="asker", buyer="professional"),
        claim(f"c{c1}", "I'd pay $5 a month", kind="wtp_direct"),
    ]})
    rep = run(conn, llm)
    assert (rep.items_done, rep.claims_kept, rep.claims_dropped) == (1, 2, 0)
    rows = {r["kind"]: r for r in conn.execute("SELECT * FROM claims")}
    assert rows["explicit_demand"]["comment_id"] is None and rows["explicit_demand"]["role"] == "asker"
    assert rows["explicit_demand"]["buyer_type"] == "professional"
    assert rows["wtp_direct"]["comment_id"] == c1 and rows["wtp_direct"]["buyer_type"] is None
    assert rows["wtp_direct"]["extractor_version"] == "p-1"
    call = llm.calls[0]
    assert call["system"] == "SYS" and call["stage"] == "extract" and "[post]" in call["prompt"]


def test_fabricated_or_misplaced_quotes_are_dropped(conn, thread):
    item, c1, c2 = thread
    llm = FakeLLM({"claims": [
        claim("post", "I would absolutely love such a tool"),                  # invented
        claim(f"c{c1}", "Is there any tool for this?"),                        # real, but wrong place
        claim("c99999", "I'd pay"),                                            # no such comment
        claim("nonsense", "I'd pay"),                                          # bad source
        claim(f"c{c2}", "it works fine for me", kind="counter_evidence"),      # valid
    ]})
    rep = run(conn, llm)
    assert (rep.claims_kept, rep.claims_dropped) == (1, 4)
    assert conn.execute("SELECT kind FROM claims").fetchone()["kind"] == "counter_evidence"


def test_malformed_claims_dropped_not_fatal(conn, thread):
    llm = FakeLLM({"claims": ["junk", {"quote": "x"}, claim("post", "Is there any tool", kind="made_up"),
                              claim("post", "Is there any tool for this?")]})
    rep = run(conn, llm)
    assert (rep.claims_kept, rep.claims_dropped, rep.items_failed) == (1, 3, 0)


def test_unchanged_items_are_not_reprocessed(conn, thread):
    llm = FakeLLM({"claims": [claim("post", "Is there any tool for this?")]})
    run(conn, llm)
    rep = run(conn, llm)
    assert len(llm.calls) == 1 and rep.items_skipped == 1 and rep.items_done == 0
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1


def test_changed_content_is_reextracted_without_duplicates(conn, thread):
    item, c1, _ = thread
    llm = FakeLLM({"claims": [claim("post", "Is there any tool for this?")]})
    run(conn, llm)
    conn.execute("INSERT INTO comments (item_id, external_id, body, score) VALUES (?, 'c3', 'me too', 1)", (item,))
    conn.commit()
    rep = run(conn, llm)
    assert len(llm.calls) == 2 and rep.items_done == 1
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1       # same claim not doubled


def test_new_prompt_version_reextracts(conn, thread):
    llm = FakeLLM({"claims": []})
    run(conn, llm)
    run_id = start_run(conn, "t", "h")
    extract_items(conn, llm, run_id=run_id, system_prompt="SYS2", version="p-2", model="m")
    assert len(llm.calls) == 2


def test_failure_is_recorded_and_resumed_later(conn, thread):
    bad = FakeLLM(LLMError("claude timed out"))
    rep = run(conn, bad)
    assert rep.items_failed == 1 and rep.claims_kept == 0
    row = conn.execute("SELECT status, reason FROM work_items WHERE stage = 'extract'").fetchone()
    assert row["status"] == "failed" and "timed out" in row["reason"]
    good = FakeLLM({"claims": [claim("post", "Is there any tool for this?")]})
    rep2 = run(conn, good)                                   # resume: only the failed item is redone
    assert rep2.items_done == 1 and len(good.calls) == 1
    assert conn.execute("SELECT status FROM work_items WHERE stage='extract' ORDER BY id DESC").fetchone()[0] == "done"


def test_bad_response_shape_counts_as_failure(conn, thread):
    rep = run(conn, FakeLLM({"nope": 1}))
    assert rep.items_failed == 1


def test_budget_stops_cleanly_with_partial_results(seed, conn):
    a = seed.item("a", body="alpha wants a tool")
    b = seed.item("b", body="beta wants a tool")
    llm = FakeLLM({"claims": [claim("post", "wants a tool")]}, input_tokens=100)
    rep = run(conn, llm, budget=Budget(max_input_tokens=50), item_ids=[a, b])
    assert rep.stopped_by_budget and rep.items_done == 1 and len(llm.calls) == 1


def test_vendor_posts_only_yield_competitor_evidence(seed, conn):
    item = seed.item("v", body="Try our tool AcmeTab, only $9 a month!", flag="vendor")
    llm = FakeLLM({"claims": [
        claim("post", "Try our tool AcmeTab", kind="competitor_mention", role="vendor"),
        claim("post", "only $9 a month", kind="wtp_market", role="vendor"),
    ]})
    rep = run(conn, llm, item_ids=[item])
    assert (rep.claims_kept, rep.claims_dropped) == (1, 1)
    assert conn.execute("SELECT kind FROM claims").fetchone()["kind"] == "competitor_mention"


def test_duplicate_claims_in_one_response_stored_once(conn, thread):
    c = claim("post", "Is there any tool for this?")
    rep = run(conn, FakeLLM({"claims": [c, dict(c)]}))
    assert conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0] == 1 and rep.claims_kept == 1
