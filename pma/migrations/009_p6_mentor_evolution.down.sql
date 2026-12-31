-- 009 down：回退到 P5 的 schema（user_version 8）。
--
-- 有损之处写在这里，不用执行者去猜：
--   1. capability_registry 里 state='pending' 的行会被删除 —— 这些行是「提议已生成、
--      尚未经人确认」的能力，回退后的 schema 没有这个状态可表达。它们本来就不可路由，
--      删除不改变「谁能被派活」，但提案的落地痕迹会丢（提议本身在 capability_proposals，
--      而那张表也要删，所以等于整条自进化链路作废）。
--   2. proposal_id 列与两个触发器一并移除。
--   3. insights / capability_gaps / capability_proposals / insight_impacts 四张表整体删除，
--      其中 insight_impacts 是「用户对洞察的采纳/忽略」历史，删了无法重建 ——
--      反依赖指标的历史基线会断在回退点。
--
-- 先删触发器再重建表：触发器引用了 capability_proposals，
-- 若先 DROP 那张表，触发器的校验路径会指向不存在的表。

DROP TRIGGER IF EXISTS trg_capability_insert_needs_confirmation;
DROP TRIGGER IF EXISTS trg_capability_update_needs_confirmation;

CREATE TABLE capability_registry_p5 (
  agent_id         TEXT PRIMARY KEY,
  capability       TEXT NOT NULL UNIQUE,
  input_schema     TEXT NOT NULL,
  output_schema    TEXT NOT NULL,
  sla_json         TEXT NOT NULL,
  permissions_json TEXT NOT NULL,
  version          TEXT NOT NULL,
  state            TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active', 'disabled')),
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

INSERT INTO capability_registry_p5 (
  agent_id, capability, input_schema, output_schema, sla_json, permissions_json,
  version, state, created_at, updated_at)
SELECT agent_id, capability, input_schema, output_schema, sla_json, permissions_json,
       version, state, created_at, updated_at
FROM capability_registry
WHERE state IN ('active', 'disabled');

DROP TABLE capability_registry;

ALTER TABLE capability_registry_p5 RENAME TO capability_registry;

CREATE INDEX idx_capability_state ON capability_registry(state);

DROP TABLE IF EXISTS insight_impacts;
DROP TABLE IF EXISTS capability_proposals;
DROP TABLE IF EXISTS capability_gaps;
DROP TABLE IF EXISTS insights;

PRAGMA user_version = 8;
