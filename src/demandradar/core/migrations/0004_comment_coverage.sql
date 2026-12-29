-- How completely a discussion's comments were read.
-- comments_hidden: comments Reddit marked as hidden that are still not loaded; NULL = not checked yet.
-- comments_retry: failed tries at loading them so far; above 0, the next run or Continue tries again.
ALTER TABLE items ADD COLUMN comments_hidden INTEGER;
ALTER TABLE items ADD COLUMN comments_retry INTEGER NOT NULL DEFAULT 0;
