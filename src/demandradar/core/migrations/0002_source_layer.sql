-- Community (subreddit, store category, ...) for filtering, and idempotent comment ingest.
ALTER TABLE items ADD COLUMN community TEXT;

CREATE UNIQUE INDEX idx_comments_item_ext
    ON comments(item_id, external_id)
    WHERE external_id IS NOT NULL;
