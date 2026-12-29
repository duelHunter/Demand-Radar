"""Every comment of a discussion is collected, read and counted."""

import copy
import json

import pytest

from demandradar.core.budget import Budget
from demandradar.core.lens import load_lens
from demandradar.llm.client import FakeLLM
from demandradar.pipeline import ONLY_COMMENTS
from demandradar.render.evidence import comment_coverage
from demandradar.render.report import render_report
from demandradar.sources.cache import Cache, make_key
from demandradar.sources.fake import FakeCaller
from demandradar.sources.ingest import save_thread
from demandradar.sources.reddit import RedditSource
from demandradar.stages.collect import top_up, waiting_for_comments
from demandradar.stages.extract import build_item_prompts, extract_items
from conftest import checked
from test_pipeline import run_all

LENS = load_lens("lenses", "chrome_extension")
PLAIN, EXPANDED = "reddit_post_comments", "reddit_post_comments_expanded"
PAY = "I'd pay $10 a month for this"


class Reddit:
    """Plays redditapis.com for one discussion: a normal read shows the first `shown` comments, and
    each expanded read loads up to `per_call` more. `parents[n]` is the comment that n answers."""

    def __init__(self, parents, shown, per_call=900, extra=0):
        self.parents, self.shown, self.per_call = parents, shown, per_call
        self.total = len(parents) + extra      # `extra` were removed: counted, but never returned
        self.fail = None
        self.caller = FakeCaller({PLAIN: lambda a: self.page(range(shown)), EXPANDED: self.expanded})

    def body(self, n):
        return PAY if n == len(self.parents) - 1 else f"comment number {n} " + "text " * 20

    def page(self, ids, marks=True):
        ids = list(ids)
        nodes = {n: {"kind": "t1", "data": {"id": f"c{n}", "author": f"user{n}", "body": self.body(n), "score": -n,
                                            "parent_id": self.parent(n), "replies": ""}} for n in ids}
        top = []
        for n in ids:
            p = self.parents[n]
            if p in nodes:
                d = nodes[p]["data"]
                d["replies"] = d["replies"] or {"kind": "Listing", "data": {"children": []}}
                d["replies"]["data"]["children"].append(nodes[n])
            else:
                top.append(nodes[n])
        left = len(self.parents) - (max(ids) + 1)
        if marks and left:
            top.append({"kind": "more", "data": {"count": left, "children": ["x"], "id": "x"}})
        return {"post": {"id": "big", "title": "Is there a tab tool?", "text": "I need one", "author": "op",
                         "comments": self.total, "subreddit": "chrome", "permalink": "/r/chrome/comments/big/x/"},
                "comments": top}

    def parent(self, n):
        return "t3_big" if self.parents[n] is None else f"t1_c{self.parents[n]}"

    def expanded(self, args):
        if self.fail:
            return self.fail
        if args.get("after") and set(args) != {"id", "after"}:                 # as the real service does
            return {"error": "limit cannot be combined with after"}
        start = int(args["after"]) if args.get("after") else self.shown
        end = min(len(self.parents), start + self.per_call)
        page = self.page(range(start if args.get("after") else 0, end))
        left = len(self.parents) - end
        return {**page, "after": str(end) if left else None, "expansion": {
            "complete": not left, "comments_added": end - start, "remaining_more_comments": left,
            "stopped_reason": "call_cap" if left else None}}

    def source(self, conn):
        return RedditSource.create(conn, self.caller, Budget())

    def tools(self):
        return [name for name, _ in self.caller.calls]


def flat(n):
    return [None] * n


def test_very_large_discussion_with_nested_hidden_replies(conn):
    # 2,000 comments; every tenth starts a thread, and the rest answer the one before.
    parents = [None if n % 10 == 0 else n - 1 for n in range(2_000)]
    reddit = Reddit(parents, shown=200)
    thread = reddit.source(conn).fetch_thread("big")
    assert reddit.tools() == [PLAIN, EXPANDED, EXPANDED]                    # 200, then 900 and 900
    assert len({c.external_id for c in thread.comments}) == 2_000 and (thread.hidden, thread.retry) == (0, False)

    item = save_thread(conn, thread)
    assert conn.execute("SELECT COUNT(*) FROM comments WHERE item_id = ?", (item,)).fetchone()[0] == 2_000
    assert conn.execute("SELECT COUNT(*) FROM comments WHERE parent_id IS NULL").fetchone()[0] == 200
    prompts = build_item_prompts(conn, item)
    text = "\n".join(prompts)
    ids = [r["id"] for r in conn.execute("SELECT id FROM comments")]
    assert len(prompts) > 5 and all(f"[c{i}]" in text for i in ids)         # Claude is shown every one

    last = conn.execute("SELECT id FROM comments WHERE body = ?", (PAY,)).fetchone()["id"]

    def model(prompt):
        return {"claims": [{"source": f"c{last}", "quote": PAY, "kind": "wtp_direct", "speaker_role": "commenter",
                            "buyer_type": "unknown"}] if f"[c{last}]" in prompt else []}
    run_id = conn.execute("INSERT INTO runs (lens, started_at, config_hash) VALUES ('t', 'n', 'h')").lastrowid
    extract_items(conn, FakeLLM(model), run_id=run_id, system_prompt="s", version="v", model="m")
    assert conn.execute("SELECT comment_id FROM claims").fetchone()["comment_id"] == last
    assert comment_coverage(conn).partly == ()


def test_a_reply_chain_a_thousand_deep(conn):
    reddit = Reddit([None, *range(1_000)], shown=5, per_call=2_000)
    assert len(reddit.source(conn).fetch_thread("big").comments) == 1_001


def test_complete_discussion_costs_one_call_even_if_comments_were_removed(conn):
    reddit = Reddit(flat(16), shown=16, extra=81)
    save_thread(conn, reddit.source(conn).fetch_thread("big"))
    assert reddit.tools() == [PLAIN]
    [gap] = comment_coverage(conn).partly
    assert (gap.read, gap.total, gap.hidden) == (16, 97, 0)
    report = render_report(conn, LENS.rubric)
    assert "read 16 of 97 comments" in report and "Read 16 of 97 comments" in report
    assert "could not be loaded" not in report
    assert top_up(conn, reddit.source(conn), LENS).gained == 0 and reddit.tools() == [PLAIN]


@pytest.mark.parametrize("failure", [ConnectionError("out of credit"), {"error": "no credit"}])
def test_failed_expansion_keeps_comments_shows_the_gap_and_is_retried(conn, failure):
    reddit = Reddit(flat(30), shown=10)
    reddit.fail = failure
    source = reddit.source(conn)
    save_thread(conn, source.fetch_thread("big"))
    assert waiting_for_comments(conn, source) == 1
    [gap] = comment_coverage(conn).partly
    assert (gap.read, gap.total, gap.hidden) == (10, 30, 20)
    assert "read 10 of 30 comments (at least 20 hidden could not be loaded)" in render_report(conn, LENS.rubric)

    reddit.fail = None
    done = top_up(conn, source, LENS)
    assert (done.completed, done.gained) == (1, 20) and waiting_for_comments(conn, source) == 0
    assert reddit.tools() == [PLAIN, EXPANDED, EXPANDED]                    # the normal read is not repeated
    assert top_up(conn, source, LENS).gained == 0 and len(reddit.caller.calls) == 3


def test_expansion_that_brings_nothing_new_ends(conn):
    reddit = Reddit(flat(30), shown=10)
    stuck = {**reddit.page(range(10)), "after": "same", "expansion": {
        "complete": False, "comments_added": 0, "remaining_more_comments": 20, "stopped_reason": "call_cap"}}
    reddit.caller.responses[EXPANDED] = stuck
    thread = reddit.source(conn).fetch_thread("big")
    assert reddit.tools() == [PLAIN, EXPANDED] and (thread.hidden, thread.retry) == (20, False)


def one_discussion(prompt):
    if check := checked(prompt):
        return check
    if prompt.startswith("ROUND"):
        read = ["T1"] if "\nT1 " in prompt else []
        return {"queries": [] if read else [{"query": "tab", "community": ""}], "read": read, "stop": bool(read)}
    return {"claims": []}


@pytest.mark.parametrize("second", [ConnectionError("bad cursor"), "nothing new"])
def test_marks_with_no_comments_behind_them_do_not_keep_a_run_open(conn, second):
    """Seen on a real discussion: 4 marks left, 0 comments counted, and the next read brings nothing."""
    reddit = Reddit(flat(30), shown=10)
    reddit.caller.responses["reddit_search"] = {"posts": [reddit.page([0])["post"]]}

    def answer(args):
        first = not args.get("after")
        if not first and isinstance(second, Exception):
            raise second
        return {**reddit.page(range(20), marks=False), "after": "cursor", "expansion": {
            "complete": False, "comments_added": 10 if first else 0, "remaining_more_stubs": 4,
            "remaining_more_comments": 0, "stopped_reason": "budget"}}
    reddit.caller.responses[EXPANDED] = answer
    _, ok, _ = run_all(conn, FakeLLM(one_discussion), reddit.source(conn))
    assert ok and reddit.tools().count(EXPANDED) == 2
    [gap] = comment_coverage(conn).partly
    assert (gap.read, gap.total) == (20, 30)                                # the gap is still shown


def test_comments_that_never_load_stop_blocking_after_three_tries(conn):
    reddit = Reddit(flat(30), shown=10)
    reddit.caller.responses["reddit_search"] = {"posts": [reddit.page([0])["post"]]}
    reddit.fail = ConnectionError("no credit")
    source = reddit.source(conn)
    run_id, ok, _ = run_all(conn, FakeLLM(one_discussion), source)
    reasons = [r["reason"] for r in conn.execute(
        "SELECT reason FROM work_items WHERE stage = 'pipeline' AND status = 'failed'")]
    assert not ok and reasons == [ONLY_COMMENTS] * 2
    _, ok, said = run_all(conn, FakeLLM(one_discussion), source, run_id=run_id)
    assert not ok and "no credit" in said                                   # the reason is shown
    _, ok, _ = run_all(conn, FakeLLM(one_discussion), source, run_id=run_id)
    assert ok and reddit.tools().count(EXPANDED) == 3
    assert "read 10 of 30 comments" in render_report(conn, LENS.rubric)
    top_up(conn, source, LENS)
    assert reddit.tools().count(EXPANDED) == 3


def test_continue_marks_carry_no_count_but_are_followed(conn):
    reddit = Reddit(flat(12), shown=10)
    page = reddit.page(range(10))
    page["comments"][-1]["data"].update(count=0, children=[], id="_")
    reddit.caller.responses[PLAIN] = page
    assert len(reddit.source(conn).fetch_thread("big").comments) == 12


def test_discussions_stored_by_an_earlier_version_are_completed_once(conn):
    """They were read with a limit of 100 and nobody noted that replies were hidden."""
    reddit = Reddit(flat(30), shown=10)
    params = {"post_id": "big", "limit": 100, "sort": "top"}
    old = copy.deepcopy(reddit.page(range(10)))
    Cache(conn).put(make_key("reddit", PLAIN, params), "reddit", PLAIN, params, old, 1)
    conn.execute("UPDATE cache SET fetched_at = '2020-01-01T00:00:00+00:00'")
    for ext in ("big", "never-cached"):
        conn.execute("INSERT INTO items (source, external_id, body, fetched_at) VALUES ('reddit', ?, 'b', 'now')", (ext,))
    source = reddit.source(conn)
    assert top_up(conn, source, LENS).gained == 30 and reddit.tools() == [PLAIN, EXPANDED]
    top_up(conn, source, LENS)
    assert len(reddit.caller.calls) == 2


def test_sellers_and_bots_among_loaded_comments_are_still_flagged(conn):
    reddit = Reddit(flat(12), shown=10)
    reddit.body = lambda n: "I am a bot, and this action was performed automatically." if n == 11 else f"c {n}"
    source = reddit.source(conn)
    reddit.fail = ConnectionError("x")
    save_thread(conn, source.fetch_thread("big"))
    reddit.fail = None
    top_up(conn, source, LENS)
    assert conn.execute("SELECT flag FROM comments WHERE external_id = 'c11'").fetchone()["flag"] == "bot"


def test_run_stays_open_until_hidden_comments_are_loaded(conn):
    reddit = Reddit(flat(12), shown=10)
    reddit.caller.responses["reddit_search"] = {"posts": [reddit.page([0])["post"]]}
    reddit.fail = ConnectionError("no credit")
    run_id, ok, said = run_all(conn, FakeLLM(one_discussion), reddit.source(conn))
    assert not ok and "Continue tries again" in said and "Incomplete run" in render_report(conn, LENS.rubric)
    reddit.fail = None
    calls = len(reddit.caller.calls)
    _, ok, said = run_all(conn, FakeLLM(one_discussion), reddit.source(conn), run_id=run_id)
    assert ok and "Loaded 2 hidden comments in 1 stored discussions" in said
    assert reddit.tools()[calls:] == [EXPANDED]                             # finished work is not repeated


def test_usernames_and_ids_do_not_reach_the_database(conn):
    reddit = Reddit(flat(12), shown=10)
    page = reddit.page(range(10))
    page["post"]["author_info"] = {"fullname": "t2_secret"}
    reddit.caller.responses[PLAIN] = page
    reddit.source(conn).fetch_thread("big")
    stored = json.dumps([r[0] for r in conn.execute("SELECT response_json FROM cache")])
    assert "user11" not in stored and "t2_secret" not in stored
