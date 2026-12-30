import sqlite3

import pytest

from demandradar.core import db
from demandradar.core.models import (
    BuyerType, ClaimKind, PaymentStatus, ReviewAgent, Stance, WorkStatus,
)

TABLES = {
    "meta", "runs", "items", "comments", "claims", "ideas", "idea_claims",
    "validations", "reviews", "scores", "llm_calls", "cache", "work_items",
}


def test_migration_creates_all_tables(conn):
    names = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert TABLES <= names


def test_migrate_is_idempotent(conn):
    assert db.migrate(conn) == []
    versions = [r["version"] for r in conn.execute("SELECT version FROM schema_migrations")]
    assert versions == [1, 2, 3, 4, 5]


def test_file_database_persists(tmp_path):
    path = tmp_path / "x.db"
    c = db.connect(path)
    c.execute("INSERT INTO runs (lens, started_at, config_hash) VALUES ('l', 'n', 'h')")
    c.commit()
    c.close()
    c2 = db.connect(path)
    assert c2.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 1
    assert db.migrate(c2) == []


def test_failed_migration_rolls_back(tmp_path):
    (tmp_path / "0001_ok.sql").write_text("CREATE TABLE a (x INTEGER);")
    (tmp_path / "0002_bad.sql").write_text("CREATE TABLE b (x INTEGER); CREATE TABLE a (x INTEGER);")
    c = sqlite3.connect(":memory:")
    c.row_factory = sqlite3.Row
    with pytest.raises(db.MigrationError):
        db.migrate(c, tmp_path)
    tables = {r["name"] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "a" in tables and "b" not in tables
    assert [r["version"] for r in c.execute("SELECT version FROM schema_migrations")] == [1]


def test_bad_migration_name_rejected(tmp_path):
    (tmp_path / "oops.sql").write_text("SELECT 1;")
    with pytest.raises(db.MigrationError):
        db.migrate(sqlite3.connect(":memory:"), tmp_path)


def test_foreign_keys_enforced(conn):
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO comments (item_id, body) VALUES (999, 'x')")


def test_item_unique_per_source(seed):
    seed.item("t1")
    with pytest.raises(sqlite3.IntegrityError):
        seed.item("t1")
    seed.item("t1", source="hn")  # same id, other source is fine


@pytest.mark.parametrize("kind", list(ClaimKind))
def test_every_claim_kind_accepted(seed, kind):
    seed.claim(seed.item("i"), kind=str(kind))


def test_unknown_claim_kind_rejected(seed):
    with pytest.raises(sqlite3.IntegrityError):
        seed.claim(seed.item("i"), kind="made_up")


def test_enums_match_check_constraints(seed, conn):
    item = seed.item("i")
    for bt in BuyerType:
        conn.execute(
            "INSERT INTO claims (item_id, quote, kind, buyer_type, extractor_version)"
            " VALUES (?, 'q', 'explicit_demand', ?, 'v')", (item, str(bt)))
    for ps in PaymentStatus:
        conn.execute("INSERT INTO ideas (run_id, title, payment_status) VALUES (?, 't', ?)",
                     (seed.run_id, str(ps)))
    idea = seed.idea()
    claim = seed.claim(item)
    for st in Stance:
        conn.execute("DELETE FROM idea_claims")
        conn.execute("INSERT INTO idea_claims VALUES (?, ?, ?)", (idea, claim, str(st)))
    for ag in ReviewAgent:
        conn.execute("INSERT INTO reviews (idea_id, agent, argument) VALUES (?, ?, 'a')",
                     (idea, str(ag)))
    for ws in WorkStatus:
        conn.execute("INSERT INTO work_items (run_id, stage, key, status, updated_at)"
                     " VALUES (?, 's', ?, ?, 'n')", (seed.run_id, str(ws), str(ws)))
    for bad_sql in (
        "INSERT INTO ideas (run_id, title, payment_status) VALUES (1, 't', 'rich')",
        "INSERT INTO ideas (run_id, title, buyer_type) VALUES (1, 't', 'alien')",
        "INSERT INTO reviews (idea_id, agent, argument) VALUES (1, 'judge', 'a')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(bad_sql)


def test_new_idea_defaults_to_unproven(seed, conn):
    idea = seed.idea()
    row = conn.execute("SELECT payment_status, buyer_type FROM ideas WHERE id = ?", (idea,)).fetchone()
    assert row["payment_status"] == "unproven" and row["buyer_type"] is None


def test_salt_is_stable(conn):
    assert db.get_or_create_salt(conn) == db.get_or_create_salt(conn)


def test_many_threads_can_open_a_new_database(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    for n in range(4):
        path = tmp_path / f"{n}.db"
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: db.connect(path).close(), range(8)))
