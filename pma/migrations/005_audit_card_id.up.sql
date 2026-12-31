CREATE TABLE audit (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL,
  card TEXT NOT NULL DEFAULT 'legacy',
  card_id TEXT NULL,
  actor TEXT NOT NULL,
  action TEXT NOT NULL,
  target TEXT NOT NULL DEFAULT '',
  result TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  audit_schema_version INTEGER NOT NULL DEFAULT 1,
  CHECK (result IN ('ok', 'fail', 'skip')),
  CHECK (audit_schema_version >= 1)
);

CREATE INDEX idx_audit_card_id ON audit(card_id);

CREATE INDEX idx_audit_ts ON audit(ts);

CREATE VIEW v_audit_attribution AS
SELECT id, ts, action, actor, target, result, detail, card_id, audit_schema_version,
       CASE
         WHEN audit_schema_version < 2 THEN 'legacy_unattributable'
         WHEN card_id IS NULL THEN 'unattributed'
         ELSE 'attributed'
       END AS attribution_note
  FROM audit;

PRAGMA user_version = 5;
