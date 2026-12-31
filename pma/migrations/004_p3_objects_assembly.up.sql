-- 004_p3_objects_assembly: 对象类卡片（role / skill / resource_type / resource_instance / safety）
--   + 装配计划表 assembly_plans。
--
-- 为什么必须重建 cards：`kind` 的 CHECK 无法 ALTER（SQLite 不支持改约束），
-- 只能按官方 12 步 ALTER 程序走「建新表 → 搬数据 → DROP → RENAME」。
-- 重建期间必须关外键：DROP TABLE 会执行隐式 DELETE，若外键开着，
-- raw_segments / card_entities / card_embeddings / tasks 里引用 cards 的子行
-- 会被 ON DELETE CASCADE 一并清掉 —— 那是静默数据丢失。
--
-- requires: foreign_keys=off

CREATE TABLE cards_new (
  id                TEXT PRIMARY KEY,
  schema_version    TEXT    NOT NULL,
  kind              TEXT    NOT NULL CHECK (kind IN ('event_index', 'event_detail',
                                                     'role', 'skill', 'resource_type',
                                                     'resource_instance', 'safety')),
  parent_id         TEXT    REFERENCES cards(id) ON DELETE CASCADE,
  title             TEXT    NOT NULL,
  summary           TEXT    NOT NULL,
  detail            TEXT,
  event_type        TEXT    NOT NULL,
  state             TEXT    NOT NULL DEFAULT 'active',
  importance        REAL    NOT NULL DEFAULT 0.5 CHECK (importance BETWEEN 0 AND 1),
  confidence        REAL    NOT NULL DEFAULT 0.5 CHECK (confidence BETWEEN 0 AND 1),
  decay             REAL    NOT NULL DEFAULT 0.0 CHECK (decay BETWEEN 0 AND 1),
  event_time        TEXT    NOT NULL,
  place             TEXT,
  source            TEXT    NOT NULL DEFAULT 'api',
  raw_segment_id    TEXT,
  content_hash      TEXT    NOT NULL UNIQUE,
  last_accessed     TEXT,
  access_count      INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
  created_at        TEXT    NOT NULL,
  updated_at        TEXT    NOT NULL,
  sensitivity       TEXT    NOT NULL DEFAULT 'local_only' CHECK (sensitivity IN ('local_only', 'api_ok')),
  sensitivity_reason TEXT,
  cloud_exposed_at  TEXT,
  meta_json         TEXT    NOT NULL DEFAULT '{}',
  -- 对象类卡片的结构化正文（skill 的 steps / tools / output_schema 等）。
  -- 不单独建表：对象卡与事件卡共享 id 空间、敏感级、审计与检索入口，
  -- 拆表会让「一张卡到底是什么」取决于查哪张表。
  content_json      TEXT    NOT NULL DEFAULT '{}'
);

INSERT INTO cards_new(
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

ALTER TABLE cards_new RENAME TO cards;

CREATE INDEX IF NOT EXISTS idx_cards_kind       ON cards(kind);
CREATE INDEX IF NOT EXISTS idx_cards_event_time ON cards(event_time);
CREATE INDEX IF NOT EXISTS idx_cards_type_state ON cards(event_type, state);
CREATE INDEX IF NOT EXISTS idx_cards_parent     ON cards(parent_id);

-- 装配计划：一次装配的完整结果，锁定后不可改（hash 用于证明「没改过」）
CREATE TABLE IF NOT EXISTS assembly_plans (
  id         TEXT PRIMARY KEY,
  task_id    TEXT REFERENCES tasks(id) ON DELETE CASCADE,
  plan_json  TEXT    NOT NULL,
  status     TEXT    NOT NULL DEFAULT 'draft'
               CHECK (status IN ('draft', 'ready', 'blocked', 'executed', 'superseded')),
  locked     INTEGER NOT NULL DEFAULT 0 CHECK (locked IN (0, 1)),
  hash       TEXT    NOT NULL,
  created_at TEXT    NOT NULL,
  locked_at  TEXT
);

CREATE INDEX IF NOT EXISTS idx_plans_task ON assembly_plans(task_id);
CREATE INDEX IF NOT EXISTS idx_plans_hash ON assembly_plans(hash);

PRAGMA user_version = 4;
