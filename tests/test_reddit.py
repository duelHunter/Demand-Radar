import pytest

from demandradar.core.budget import Budget
from demandradar.sources.base import SourceError
from demandradar.sources.fake import FakeCaller
from demandradar.sources.reddit import READ_TOOLS, RedditSource, parse_search, parse_thread

# --- fixtures (shapes follow the tool descriptions and Reddit's native format) ---

RAW_SEARCH = {
    "data": {
        "after": "t3_next",
        "children": [
            {"kind": "t3", "data": {
                "id": "abc123", "title": "Is there a tool that exports tabs?", "author": "alice",
                "selftext": "I wish there was a tool for this.", "num_comments": 12, "score": 40,
                "permalink": "/r/chrome/comments/abc123/is_there_a_tool/", "subreddit": "chrome",
                "created_utc": 1767225600}},
            {"kind": "t3", "data": {
                "id": "def456", "title": "Another post", "author": "[deleted]", "selftext": "",
                "num_comments": 0, "permalink": "/r/chrome/comments/def456/x/", "subreddit": "chrome"}},
        ],
    }
}

FLAT_SEARCH = {
    "posts": [{"id": "t3_zzz", "title": "Flat", "author": "bob", "text": "body text",
               "comments": 3, "permalink": "/r/webdev/comments/zzz/flat/", "subreddit": "webdev"}],
    "after": "cursor1",
}

RAW_THREAD = [
    {"kind": "Listing", "data": {"children": [{"kind": "t3", "data": {
        "id": "abc123", "title": "Is there a tool that exports tabs?", "author": "alice",
        "selftext": "I wish there was a tool for this.", "num_comments": 4,
        "permalink": "/r/chrome/comments/abc123/is_there_a_tool/", "subreddit": "chrome"}}]}},
    {"kind": "Listing", "data": {"children": [
        {"kind": "t1", "data": {
            "id": "c1", "author": "carol", "body": "I'd pay $5 for that", "score": 10,
            "parent_id": "t3_abc123",
            "replies": {"kind": "Listing", "data": {"children": [
                {"kind": "t1", "data": {"id": "c2", "author": "alice", "body": "Same here", "score": 2,
                                        "parent_id": "t1_c1", "replies": ""}},
                {"kind": "more", "data": {"children": ["c9"]}},
            ]}}}},
        {"kind": "t1", "data": {"id": "c3", "author": "[deleted]", "body": "[deleted]", "parent_id": "t3_abc123"}},
        {"kind": "t1", "data": {"id": "c4", "author": "dave", "body": "Try the existing one", "score": 1,
                                "parent_id": "t3_abc123", "replies": ""}},
    ]}},
]


def make_source(conn, responses, **kw):
    caller = FakeCaller(responses)
    return RedditSource.create(conn, caller, Budget(), **kw), caller


# --- parsing ---

def test_parse_raw_search():
    res = parse_search(RAW_SEARCH)
    assert [i.external_id for i in res.items] == ["abc123", "def456"]
    first = res.items[0]
    assert first.title.startswith("Is there") and first.community == "chrome"
    assert first.url == "https://www.reddit.com/r/chrome/comments/abc123/is_there_a_tool/"
    assert first.body == "I wish there was a tool for this." and first.engagement == 12
    assert first.created_at == "2026-01-01T00:00:00+00:00" and first.source == "reddit"
    assert res.after == "t3_next"


def test_parse_flat_search_and_prefix_stripped():
    res = parse_search(FLAT_SEARCH)
    assert res.items[0].external_id == "zzz" and res.items[0].body == "body text"
    assert res.items[0].engagement == 3 and res.after == "cursor1"


@pytest.mark.parametrize("empty", [{}, {"posts": []}, [], {"data": {"children": []}}])
def test_parse_empty_search(empty):
    assert parse_search(empty).items == ()


def test_error_response_raises():
    with pytest.raises(SourceError):
        parse_search({"error": "rate limited"})


def test_parse_thread_tree():
    t = parse_thread(RAW_THREAD)
    assert t.item.external_id == "abc123" and t.item.body.startswith("I wish")
    by_id = {c.external_id: c for c in t.comments}
    assert set(by_id) == {"c1", "c2", "c4"}                 # deleted and 'more' stubs skipped
    assert by_id["c1"].parent_external_id is None
    assert by_id["c2"].parent_external_id == "c1"
    assert by_id["c1"].body == "I'd pay $5 for that" and by_id["c1"].score == 10


def test_parse_thread_without_post_raises():
    with pytest.raises(SourceError):
        parse_thread({"comments": []})


# --- source behaviour ---

def test_read_only_allowlist_has_no_write_or_premium_tools():
    for tool in ("reddit_comment", "reddit_submit", "reddit_vote", "reddit_dm", "reddit_login",
                 "reddit_monitor_add", "reddit_deep_comment_search", "reddit_post_comments_expanded"):
        assert tool not in READ_TOOLS


def test_search_sends_clean_params_and_hashes_authors(conn):
    src, caller = make_source(conn, {"reddit_search": RAW_SEARCH})
    res = src.search("is there a tool", scope="chrome", window="month", limit=500)
    name, args = caller.calls[0]
    assert name == "reddit_search"
    assert args == {"q": "is there a tool", "subreddit": "chrome", "sort": "relevance",
                    "t": "month", "limit": 100}                  # None dropped, limit clamped
    assert res.items[0].author_hash not in (None, "alice") and len(res.items[0].author_hash) == 16
    assert res.items[1].author_hash is None                      # "[deleted]"
    assert "alice" not in conn.execute("SELECT response_json FROM cache").fetchone()[0]


def test_search_is_cached(conn):
    src, caller = make_source(conn, {"reddit_search": RAW_SEARCH})
    a = src.search("q")
    b = src.search("q")
    assert a == b and len(caller.calls) == 1


def test_same_author_gets_same_hash_across_calls(conn):
    src, _ = make_source(conn, {"reddit_search": RAW_SEARCH, "reddit_post_comments": RAW_THREAD})
    post_hash = src.search("q").items[0].author_hash
    thread = src.fetch_thread("abc123")
    alice_reply = next(c for c in thread.comments if c.external_id == "c2")
    assert alice_reply.author_hash == post_hash == thread.item.author_hash


@pytest.mark.parametrize("ref,expected", [
    ("abc123", {"post_id": "abc123"}),
    ("t3_abc123", {"post_id": "abc123"}),
    ("/r/chrome/comments/abc123/x/", {"permalink": "/r/chrome/comments/abc123/x/"}),
    ("https://www.reddit.com/r/chrome/comments/abc123/x/", {"url": "https://www.reddit.com/r/chrome/comments/abc123/x/"}),
])
def test_fetch_thread_reference_forms(conn, ref, expected):
    src, caller = make_source(conn, {"reddit_post_comments": RAW_THREAD})
    src.fetch_thread(ref, limit=50)
    name, args = caller.calls[0]
    assert name == "reddit_post_comments"
    assert args == {**expected, "limit": 50, "sort": "top"}


def test_failed_call_surfaces_as_sourceerror(conn):
    src, _ = make_source(conn, {"reddit_search": ConnectionError("boom")})
    with pytest.raises(SourceError):
        src.search("q")
