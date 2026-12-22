-- Initial schema. Keep CHECK lists in sync with core/models.py (a test enforces this).

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE runs (
    id          INTEGER PRIMARY KEY,
    lens        TEXT NOT NULL,
    started_at  TEXT NOT NULL,
    config_hash TEXT NOT NULL
);

-- A source document: thread, post, issue, review, listing.
CREATE TABLE items (
    id          INTEGER PRIMARY KEY,
    source      TEXT NOT NULL,
    external_id TEXT NOT NULL,
    url         TEXT,
    title       TEXT,
    author_hash TEXT,
    created_at  TEXT,
    engagement  INTEGER,
    body        TEXT NOT NULL DEFAULT '',
    fetched_at  TEXT NOT NULL,
    -- Set at ingest by lens ignore rules. Flagged items are kept (as competitor
    -- evidence) but never count towards independence.
    flag        TEXT CHECK (flag IN ('vendor', 'bot')),
    UNIQUE (source, external_id)
);

CREATE TABLE comments (
    id          INTEGER PRIMARY KEY,
    item_id     INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    external_id TEXT,
    parent_id   INTEGER REFERENCES comments(id) ON DELETE CASCADE,
    author_hash TEXT,
    body        TEXT NOT NULL,
    score       INTEGER
);
CREATE INDEX idx_comments_item ON comments(item_id);

-- An atomic statement extracted by the LLM. comment_id NULL means it was
-- quoted from the item body itself.
CREATE TABLE claims (
    id                INTEGER PRIMARY KEY,
    item_id           INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    comment_id        INTEGER REFERENCES comments(id) ON DELETE CASCADE,
    quote             TEXT NOT NULL,
    kind              TEXT NOT NULL CHECK (kind IN (
        'explicit_demand', 'implicit_demand',
        'wtp_direct', 'wtp_spend', 'wtp_market', 'wtp_cost',
        'competitor_mention', 'counter_evidence')),
    role              TEXT,
    buyer_type        TEXT CHECK (buyer_type IN ('individual', 'professional', 'business')),
    extractor_version TEXT NOT NULL
);
CREATE INDEX idx_claims_item ON claims(item_id);

CREATE TABLE ideas (
    id              INTEGER PRIMARY KEY,
    run_id          INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    title           TEXT NOT NULL,
    problem         TEXT,
    lens_data       TEXT,            -- JSON
    manual_override TEXT,            -- JSON: merge/split decisions re-applied on later runs
    -- Computed in code from claims, never typed. 'unproven' is neutral, not negative.
    payment_status  TEXT NOT NULL DEFAULT 'unproven'
                    CHECK (payment_status IN ('proven', 'likely', 'unproven')),
    -- Label for filtering only. Never enters a score.
    buyer_type      TEXT CHECK (buyer_type IN ('individual', 'professional', 'business'))
);
CREATE INDEX idx_ideas_run ON ideas(run_id);

CREATE TABLE idea_claims (
    idea_id  INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    claim_id INTEGER NOT NULL REFERENCES claims(id) ON DELETE CASCADE,
    stance   TEXT NOT NULL CHECK (stance IN ('supports', 'contradicts')),
    PRIMARY KEY (idea_id, claim_id)
);

CREATE TABLE validations (
    id         INTEGER PRIMARY KEY,
    idea_id    INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    validator  TEXT NOT NULL,
    result     TEXT NOT NULL,        -- JSON
    model      TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE reviews (
    id              INTEGER PRIMARY KEY,
    idea_id         INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    agent           TEXT NOT NULL CHECK (agent IN ('advocate', 'skeptic', 'scorer')),
    argument        TEXT NOT NULL,
    cited_claim_ids TEXT NOT NULL DEFAULT '[]',   -- JSON array
    verdict         TEXT
);

CREATE TABLE scores (
    id            INTEGER PRIMARY KEY,
    idea_id       INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    criterion     TEXT NOT NULL,
    value         REAL NOT NULL,
    rationale     TEXT,
    scorer_version TEXT,
    run_seed      INTEGER
);
CREATE INDEX idx_scores_idea ON scores(idea_id);

CREATE TABLE llm_calls (
    id          INTEGER PRIMARY KEY,
    stage       TEXT NOT NULL,
    model       TEXT NOT NULL,
    prompt_hash TEXT NOT NULL,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cost        REAL NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

-- Cached source responses. Doubles as the raw archive the quote check can verify against.
CREATE TABLE cache (
    key           TEXT PRIMARY KEY,
    source        TEXT NOT NULL,
    request_json  TEXT NOT NULL,
    response_json TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    ttl           INTEGER NOT NULL    -- seconds
);

-- Per-unit work tracking so `resume` can redo only failed and missing work.
CREATE TABLE work_items (
    id         INTEGER PRIMARY KEY,
    run_id     INTEGER NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
    stage      TEXT NOT NULL,
    key        TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'done', 'failed')),
    reason     TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (run_id, stage, key)
);
