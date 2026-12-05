-- FactoryIQ: Human review audit trail
-- Forward-only migration; safe to run on an existing database.
--
-- Design decisions:
--   • Append-only: rows are never updated or deleted.
--   • No reviewer identity column: MCP_HUMAN_TOKEN is a shared secret, not a
--     per-person identity; fabricating a reviewer field would be misleading.
--   • notes is nullable: NULL when the reviewer submits no comment.
--   • reviewed_at defaults to now() so the timestamp is set by the DB inside
--     the same transaction as the investigation status update.
--   • Multiple rows per investigation are allowed (audit history).

CREATE TABLE IF NOT EXISTS review_decisions (
    decision_id         UUID        PRIMARY KEY DEFAULT gen_random_uuid(),
    investigation_id    UUID        NOT NULL
                            REFERENCES investigations(investigation_id)
                            ON DELETE RESTRICT,
    decision            TEXT        NOT NULL
                            CHECK (decision IN ('approved', 'rejected')),
    notes               TEXT,
    reviewed_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Fast lookup of all decisions for one investigation, most-recent first.
CREATE INDEX IF NOT EXISTS review_decisions_investigation_id
    ON review_decisions (investigation_id, reviewed_at DESC);
