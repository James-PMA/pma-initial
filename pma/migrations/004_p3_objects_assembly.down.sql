-- 004 down: 回到 user_version = 3（cards 只允许 event_index / event_detail，无装配计划）。
--
-- 顺序有讲究：
--   1) 先 DROP assembly_plans —— 它外键指向 tasks，留着会拦住后面的表重建；
--   2) 再删对象类卡片 —— 旧 CHECK 下这些 kind 非法，搬回去会整条语句失败。
--      这是**降级的数据损失**：对象卡（role/skill/resource_instance 等）在 v3 里没有位置，
--      与 003 down 删 holdout_p2 行是同一类取舍，必须让调用方知情。
--
-- requires: foreign_keys=off

DROP TABLE IF EXISTS assembly_plans;

DELETE FROM cards WHERE kind IN ('role', 'skill', 'resource_type', 'resource_instance', 'safety');

CREATE TABLE cards_old (
  id             TEXT PRIMARY KEY,
  schema_version TEXT    NOT NULL,
  kind           TEXT    NOT NULL CHECK (kind IN ('event_index', 'event_detail')),
  parent_id      TEXT    REFERENCES cards(id) ON DELETE CASCADE,
  title          TEXT    NOT NULL,
  summary        TEXT    NOT NULL,
  detail         TEXT,
  event_type     TEXT    NOT NULL,
  state          TEXT    NOT NULL DEFAULT 'active',
  importance     REAL    NOT NULL DEFAULT 0.5 CHECK (importance BETWEEN 0 AND 1),
  confidence     REAL    NOT NULL DEFAULT 0.5 CHECK (confidence BETWEEN 0 AND 1),
  decay          REAL    NOT NULL DEFAULT 0.0 CHECK (decay BETWEEN 0 AND 1),
  event_time     TEXT    NOT NULL,
  place          TEXT,
  source         TEXT    NOT NULL DEFAULT 'api',
  raw_segment_id TEXT,
  content_hash   TEXT    NOT NULL UNIQUE,
  last_accessed  TEXT,
  access_count   INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
  created_at     TEXT    NOT NULL,
  updated_at     TEXT    NOT NULL,
  sensitivity    TEXT    NOT NULL DEFAULT 'local_only' CHECK (sensitivity IN ('local_only', 'api_ok')),
  sensitivity_reason TEXT,
  cloud_exposed_at   TEXT,
  meta_json      TEXT    NOT NULL DEFAULT '{}'
);

INSERT INTO cards_old(
  id, schema_version, kind, parent_id, title, summary, detail, event_type, state,
  importance, confidence, decay, event_time, place, source, raw_segment_id,
  content_hash, last_accessed, access_count, created_at, updated_at,
  sensitivity, sensitivity_reason, cloud_exposed_at, meta_json
)
SELECT
  id, schema_version, kind, parent_id, title, summary, detail, event_type, state,
  importance, confidence, decay, event_time, place, source, raw_segment_id,
  content_hash, last_accessed, access_count, created_at, updated_at,
  sensitivity, sensitivity_reason, cloud_exposed_at, meta_json
FROM cards;

DROP TABLE cards;

ALTER TABLE cards_old RENAME TO cards;

CREATE INDEX IF NOT EXISTS idx_cards_kind       ON cards(kind);
CREATE INDEX IF NOT EXISTS idx_cards_event_time ON cards(event_time);
CREATE INDEX IF NOT EXISTS idx_cards_type_state ON cards(event_type, state);
CREATE INDEX IF NOT EXISTS idx_cards_parent     ON cards(parent_id);

PRAGMA user_version = 3;
