-- Comments can be promotional too, not only whole posts.
ALTER TABLE comments ADD COLUMN flag TEXT CHECK (flag IN ('vendor', 'bot'));

-- One claim with everything needed to judge it. `promotional` = 1 when the post or comment is
-- flagged, or the extractor identified the speaker as a vendor. Promotional claims are kept as
-- competitor evidence but never count as demand, payment or counter evidence.
CREATE VIEW claim_evidence AS
SELECT c.id AS claim_id, c.item_id, c.comment_id, c.quote, c.kind, c.role, c.buyer_type,
       i.source, i.community, i.title, i.url, i.created_at, i.body AS item_body,
       -- A comment by an unknown author stays unknown; it is not credited to the poster.
       CASE WHEN c.comment_id IS NULL THEN i.author_hash ELSE cm.author_hash END AS author_hash,
       CASE WHEN i.flag IS NOT NULL OR cm.flag IS NOT NULL OR c.role = 'vendor'
            THEN 1 ELSE 0 END AS promotional
FROM claims c
JOIN items i ON i.id = c.item_id
LEFT JOIN comments cm ON cm.id = c.comment_id;
