import pytest

from demandradar.core import db


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def seed(conn):
    """Helpers to build small evidence graphs."""

    class Seed:
        def __init__(self):
            self.conn = conn
            self.run_id = conn.execute(
                "INSERT INTO runs (lens, started_at, config_hash) VALUES ('t', 'now', 'h')"
            ).lastrowid

        def idea(self, title="idea"):
            return conn.execute(
                "INSERT INTO ideas (run_id, title) VALUES (?, ?)", (self.run_id, title)
            ).lastrowid

        def item(self, ext, body="body", source="reddit", author="a", flag=None):
            return conn.execute(
                "INSERT INTO items (source, external_id, body, author_hash, fetched_at, flag)"
                " VALUES (?, ?, ?, ?, 'now', ?)",
                (source, ext, body, author, flag),
            ).lastrowid

        def comment(self, item_id, body="c", author="c1"):
            return conn.execute(
                "INSERT INTO comments (item_id, body, author_hash) VALUES (?, ?, ?)",
                (item_id, body, author),
            ).lastrowid

        def claim(self, item_id, comment_id=None, kind="explicit_demand", quote="q"):
            return conn.execute(
                "INSERT INTO claims (item_id, comment_id, quote, kind, extractor_version)"
                " VALUES (?, ?, ?, ?, 'v1')",
                (item_id, comment_id, quote, kind),
            ).lastrowid

        def link(self, idea_id, claim_id, stance="supports"):
            conn.execute(
                "INSERT INTO idea_claims (idea_id, claim_id, stance) VALUES (?, ?, ?)",
                (idea_id, claim_id, stance),
            )

    return Seed()
