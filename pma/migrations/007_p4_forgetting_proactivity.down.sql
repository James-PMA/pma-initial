-- 007_p4_forgetting_proactivity.down: 删掉 P4 新增的两张表与 cards 的两个列。
-- 顺序不能颠倒：先删索引（引用了要删的列）→ 再删列 → 最后才降版本号。

DROP INDEX IF EXISTS idx_pending_proactive_status;

DROP TABLE IF EXISTS pending_proactive;

DROP TABLE IF EXISTS runtime_settings;

DROP INDEX IF EXISTS idx_cards_pinned;

DROP INDEX IF EXISTS idx_cards_state;

ALTER TABLE cards DROP COLUMN state_changed_at;

ALTER TABLE cards DROP COLUMN pinned;

PRAGMA user_version = 6;
