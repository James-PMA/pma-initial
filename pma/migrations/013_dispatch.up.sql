-- 013 派单与节点回报（D-166）
--
-- 为什么另建表，不复用 tasks，也不塞 cards.meta_json：
--   1. tasks 只有 7 个状态，装不下「哪个节点到点没回来」。任务失败和任务停滞是两件事，
--      前者有状态、后者只有一个「应该报而没报」的时间点。
--   2. 节点塞进 meta_json 就没法按时间扫逾期 —— 扫描要么全表反序列化，要么不扫。
--      而「扫逾期」正是这套东西存在的理由。
--   3. 派单对象是「我自己 / 单个专家 / 专家团」，不是 actor 卡。专家团不是人，
--      给它建一张角色卡会让「谁在负责」这个问题有两个答案（卡里一个、派单里一个）。
--      actor 卡只放人，派单用文本记对象。
--
-- 外键全部指向 tasks：派单脱离任务就是一张便条，而便条不该有独立生命周期。

CREATE TABLE IF NOT EXISTS dispatch_orders (
  id                 TEXT PRIMARY KEY,
  -- 一张任务卡只能有一张派单。派两次意味着第一次没关，那是数据错，不是业务。
  task_id            TEXT NOT NULL UNIQUE REFERENCES tasks(id) ON DELETE CASCADE,
  assignee_kind      TEXT NOT NULL CHECK (assignee_kind IN ('self', 'expert', 'expert_team')),
  assignee_name      TEXT,
  -- 派单书原文。要求写清「要什么、边界在哪、不给什么」，不允许只写一个标题。
  brief              TEXT NOT NULL,
  acceptance         TEXT,
  status             TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'waiting', 'reported', 'closed', 'abandoned')),
  sensitivity        TEXT NOT NULL DEFAULT 'local_only'
                     CHECK (sensitivity IN ('local_only', 'api_ok')),
  created_at         TEXT NOT NULL,
  updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dispatch_orders_status ON dispatch_orders(status);
CREATE INDEX IF NOT EXISTS idx_dispatch_orders_assignee ON dispatch_orders(assignee_kind, status);

CREATE TABLE IF NOT EXISTS dispatch_milestones (
  id             TEXT PRIMARY KEY,
  order_id       TEXT NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
  seq            INTEGER NOT NULL,
  name           TEXT NOT NULL,
  -- 允许为空：有些节点只能等外部回执，定不出时间。空值不参与逾期扫描，
  -- 但要出现在 brief 里 —— 不写时间不等于不用看。
  due_time       TEXT,
  status         TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'done', 'missed', 'waived')),
  reported_at    TEXT,
  evidence       TEXT,
  created_at     TEXT NOT NULL,
  updated_at     TEXT NOT NULL,
  UNIQUE (order_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_dispatch_milestones_due
  ON dispatch_milestones(status, due_time);
CREATE INDEX IF NOT EXISTS idx_dispatch_milestones_order
  ON dispatch_milestones(order_id, seq);

CREATE TABLE IF NOT EXISTS dispatch_reports (
  id          TEXT PRIMARY KEY,
  order_id    TEXT NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL
              CHECK (kind IN ('open', 'progress', 'milestone', 'anomaly', 'close')),
  body        TEXT NOT NULL,
  actor       TEXT NOT NULL DEFAULT 'agent',
  created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dispatch_reports_order
  ON dispatch_reports(order_id, created_at);

-- 与 001-012 同约定：升到 013。少这一行，PRAGMA user_version 会停在 12，
-- 而 /health 的 db_user_version 读的就是它 —— 版本号对不上，排查时第一步就被误导。
PRAGMA user_version = 13;
