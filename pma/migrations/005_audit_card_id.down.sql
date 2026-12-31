DROP VIEW IF EXISTS v_audit_attribution;

DROP INDEX IF EXISTS idx_audit_ts;

DROP INDEX IF EXISTS idx_audit_card_id;

DROP TABLE IF EXISTS audit;

PRAGMA user_version = 4;
