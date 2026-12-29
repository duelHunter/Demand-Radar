-- How completely a discussion's comments were read.
-- comments_hidden: comments Reddit marked as hidden that are still not loaded; NULL = not checked yet.
-- comments_retry: 1 when loading them failed, so the next run or Continue tries again.
ALTER TABLE items ADD COLUMN comments_hidden INTEGER;
ALTER TABLE items ADD COLUMN comments_retry INTEGER NOT NULL DEFAULT 0;
