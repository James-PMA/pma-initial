-- 002: P2 敏感级（local_only / api_ok）+ 任务与纠错
-- 设计要点：
-- 1. sensitivity 是硬边界：默认 local_only，只有显式标 api_ok 才允许进云模型。
-- 2. 已有 P1 卡片全部迁移为 local_only（宁可挡住也不能误发云）。
-- 3. raw_segments 继承所属 card 的敏感级，避免「卡是 api_ok、原文是 local_only」的错配。
-- 4. 任务/偏好的类型专属字段放 cards.meta_json，避免为每类再加列（类型仍在 event_type）。

ALTER TABLE cards ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'local_only' CHECK (sensitivity IN ('local_only', 'api_ok'));
ALTER TABLE cards ADD COLUMN sensitivity_reason TEXT;
ALTER TABLE cards ADD COLUMN cloud_exposed_at TEXT;
ALTER TABLE cards ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}';

ALTER TABLE raw_segments ADD COLUMN sensitivity TEXT NOT NULL DEFAULT 'local_only' CHECK (sensitivity IN ('local_only', 'api_ok'));

UPDATE cards SET sensitivity = 'local_only',
                 sensitivity_reason = COALESCE(sensitivity_reason, 'p1_migration_default')
 WHERE sensitivity = 'local_only';
UPDATE raw_segments SET sensitivity = COALESCE(
    (SELECT c.sensitivity FROM cards c WHERE c.id = raw_segments.card_id), 'local_only');

CREATE TABLE IF NOT EXISTS tasks (
  id                 TEXT PRIMARY KEY,
  card_id            TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  source_event_id    TEXT REFERENCES cards(id) ON DELETE SET NULL,
  title              TEXT NOT NULL,
  status             TEXT NOT NULL CHECK (status IN ('pending_confirm', 'todo', 'in_progress',
                                                     'blocked', 'done', 'cancelled', 'failed')),
  deliverable        TEXT,
  due_time           TEXT,
  acceptance         TEXT,
  sensitivity        TEXT NOT NULL DEFAULT 'local_only' CHECK (sensitivity IN ('local_only', 'api_ok')),
  sensitivity_reason TEXT,
  confidence         REAL NOT NULL DEFAULT 0.5 CHECK (confidence BETWEEN 0 AND 1),
  origin             TEXT NOT NULL DEFAULT 'rule',
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_card ON tasks(card_id);
CREATE INDEX IF NOT EXISTS idx_tasks_sensitivity ON tasks(sensitivity);

CREATE TABLE IF NOT EXISTS task_events (
  id          TEXT PRIMARY KEY,
  task_id     TEXT NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  from_status TEXT,
  to_status   TEXT NOT NULL,
  actor       TEXT NOT NULL,
  note        TEXT,
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_task_events_task ON task_events(task_id);

PRAGMA user_version = 2;
