import pytest

from demandradar.core.budget import Budget
from demandradar.core.invariants import add_claim
from demandradar.sources.base import CommentData, ItemData, SearchResult, Source, Thread
from demandradar.sources.fake import FakeCaller, FakeSource
from demandradar.sources.ingest import save_item, save_thread
from demandradar.sources.reddit import RedditSource
from test_reddit import RAW_SEARCH, RAW_THREAD

ITEM = ItemData(source="fake", external_id="t1", title="Need a tab exporter", body="I wish there was a tool",
                author_hash="h-op", community="chrome", engagement=2)
THREAD = Thread(ITEM, (
    CommentData("c1", None, "h-1", "I'd pay $5 for that", 3),
    CommentData("c2", "c1", "h-2", "Same here", 1),
))


# --- ingest ---

def test_save_thread_links_parents(conn):
    item_id = save_thread(conn, THREAD)
    rows = {r["external_id"]: r for r in conn.execute("SELECT * FROM comments WHERE item_id = ?", (item_id,))}
    assert rows["c1"]["parent_id"] is None
    assert rows["c2"]["parent_id"] == rows["c1"]["id"]
    assert conn.execute("SELECT community FROM items").fetchone()[0] == "chrome"


def test_save_thread_is_idempotent(conn):
    first = save_thread(conn, THREAD)
    again = save_thread(conn, THREAD)
    assert first == again
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0] == 2


def test_reply_listed_before_parent_still_links(conn):
    reply_first = Thread(ITEM, (THREAD.comments[1], THREAD.comments[0]))
    item_id = save_thread(conn, reply_first)
    c2 = conn.execute("SELECT parent_id FROM comments WHERE external_id = 'c2' AND item_id = ?", (item_id,)).fetchone()
    assert c2["parent_id"] is not None


def test_empty_body_does_not_erase_existing_body(conn):
    save_item(conn, ITEM)
    stub = ItemData(source="fake", external_id="t1", title="Need a tab exporter", body="")
    save_item(conn, stub)
    assert conn.execute("SELECT body FROM items").fetchone()[0] == "I wish there was a tool"


def test_resave_keeps_flag(conn):
    save_item(conn, ITEM)
    conn.execute("UPDATE items SET flag = 'vendor'")
    save_item(conn, ITEM)
    assert conn.execute("SELECT flag FROM items").fetchone()[0] == "vendor"


def test_ingested_text_supports_the_quote_check(conn):
    item_id = save_thread(conn, THREAD)
    cid = conn.execute("SELECT id FROM comments WHERE external_id = 'c1'").fetchone()[0]
    assert add_claim(conn, item_id=item_id, comment_id=cid, quote="I'd pay $5",
                     kind="wtp_direct", extractor_version="v1") is not None
    assert add_claim(conn, item_id=item_id, comment_id=cid, quote="I'd pay $50",
                     kind="wtp_direct", extractor_version="v1") is None


# --- contract: every Source passes the same checks ---

def make_fake(conn):
    return FakeSource([THREAD], name="fake"), "t1", "tab"


def make_reddit(conn):
    caller = FakeCaller({"reddit_search": RAW_SEARCH, "reddit_post_comments": RAW_THREAD})
    return RedditSource.create(conn, caller, Budget()), "abc123", "tool"


@pytest.fixture(params=[make_fake, make_reddit], ids=["fake", "reddit"])
def case(request, conn):
    return request.param(conn)


def test_contract_search(case):
    source, _, query = case
    assert isinstance(source, Source) and source.name
    res = source.search(query)
    assert isinstance(res, SearchResult) and res.items
    for item in res.items:
        assert item.source == source.name and item.external_id


def test_contract_fetch_thread(case):
    source, ref, _ = case
    thread = source.fetch_thread(ref)
    assert isinstance(thread, Thread) and thread.item.external_id == ref
    ids = {c.external_id for c in thread.comments}
    assert all(c.parent_external_id is None or c.parent_external_id in ids for c in thread.comments)


def test_contract_end_to_end_into_database(case, conn):
    source, ref, _ = case
    item_id = save_thread(conn, source.fetch_thread(ref))
    row = conn.execute("SELECT source, external_id FROM items WHERE id = ?", (item_id,)).fetchone()
    assert (row["source"], row["external_id"]) == (source.name, ref)
