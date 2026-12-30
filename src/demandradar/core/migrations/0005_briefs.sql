-- The one-page brief of an idea, written on request. `version` changes with the evidence, the
-- review and the prompt, which is how an out-of-date brief is recognised.
CREATE TABLE briefs (
    idea_id    INTEGER PRIMARY KEY REFERENCES ideas(id) ON DELETE CASCADE,
    content    TEXT NOT NULL,       -- JSON, see stages/brief.py
    version    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
