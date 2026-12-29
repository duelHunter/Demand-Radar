import re

import pytest

from demandradar.core import db


def checked(prompt, sellers=(), label="wtp_direct"):
    """Plays the model for the two checks, or returns None if the prompt is not one of them."""
    ids = [int(i) for i in re.findall(r"^\[[PQ](\d+)\]", prompt, re.M)]
    if prompt.startswith("POSTS"):
        return {"answers": [{"id": i, "seller": i in sellers} for i in ids]}
    if prompt.startswith("QUOTES"):
        return {"answers": [{"id": i, "label": label} for i in ids]}
    if prompt.startswith("REVIEW: scorer"):
        return {"scores": [{"criterion": c, "value": 60, "rationale": "Judged."} for c in
                           ("severity", "extension_suitability", "market", "competition", "mvp_feasibility")]}
    if prompt.startswith("REVIEW: "):
        first = int(re.search(r"^C(\d+) \[", prompt, re.M).group(1))
        return {"points": [{"text": "People ask for this.", "claims": [first]}], "verdict": "Worth a look."}
    return None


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
