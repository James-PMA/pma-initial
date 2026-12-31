-- 009_p6_mentor_evolution: 洞察卡 + 能力缺口 + 扩展提议 + 影响日志（P6）。
--
-- ## 为什么 evidence_json 上带了 CHECK
--
-- 「洞察必须有依据」如果是调用方约定，它就只是一句注释：任何一次疏忽都能写进一条
-- 没有依据的洞察，而洞察的害处恰好在这里 —— 它长得像结论，用户很难分辨哪条是算出来的、
-- 哪条是编的。所以这条约束放在数据层：
--
--   CHECK (json_array_length(evidence_json) > 0)
--
-- 空数组、非法 JSON、NULL 一律被 SQLite 拒绝。写入侧因此不需要「记得校验」，
-- 校验失败也无法靠异常分支绕过（想绕只能去掉这条约束，那是一次显式的 schema 变更）。
--
-- ## 为什么「事实/推论/猜测」是列而不是 content 的前缀
--
-- 分级是**可统计的属性**，不是文案风格。「这三周生成的 40 条洞察里有多少条是 inference」
-- 必须能一条 SQL 查出来，否则没法回答「这个生成器到底在推测还是在陈述」。
-- 写成 content 前缀就只能全文检索，且任何改文案的人都会顺手破坏格式。
--
-- ## 为什么 capability_registry 要重建
--
-- 两个改动都动到约束层：新增 proposal_id 列（区分「代码内置能力」与「来自提议的能力」），
-- state 增加 'pending'（D3 要求「即使强行写入，state 也必须是 pending」）。
-- SQLite 改 CHECK 只能重建表，故本脚本建新表 → 搬数据 → 换名 → 重建索引与触发器。
--
-- ## 触发器是 D3 的真正落点
--
-- 光有「approve 接口」不构成约束：任何能拿到库连接的人（或未来某个 Agent 的 bug）
-- 都可以直接 INSERT 一行 state='active'。触发器把这条路径钉死：
--
--   来自提议（proposal_id 非空）的行，只要对应提议不是 confirmed，就不许以
--   任何非 pending 的状态落库 —— INSERT 与 UPDATE 各挡一次。
--
-- 内置能力（proposal_id IS NULL）不受影响：P5 的 ensure_registry 在启动时照常写 active，
-- 它们来自代码，不来自自进化路径。
--
-- 注意：触发器里不能出现 `--`（迁移脚本按行剥注释），`SELECT RAISE(...); END;`
-- 必须与 END 同行 —— 切分器只在行尾分号处收句。

CREATE TABLE insights (
  id            TEXT PRIMARY KEY,
  type          TEXT NOT NULL CHECK (type IN ('observation', 'advice', 'risk', 'opportunity')),
  claim_kind    TEXT NOT NULL CHECK (claim_kind IN ('fact', 'inference', 'speculation')),
  content       TEXT NOT NULL,
  evidence_json TEXT NOT NULL CHECK (json_array_length(evidence_json) > 0),
  confidence    REAL NOT NULL CHECK (confidence BETWEEN 0 AND 1),
  status        TEXT NOT NULL DEFAULT 'pending'
                  CHECK (status IN ('pending', 'adopted', 'dismissed')),
  user_feedback TEXT,
  rule          TEXT NOT NULL,
  topic_key     TEXT NOT NULL,
  sensitivity   TEXT NOT NULL CHECK (sensitivity IN ('local_only', 'api_ok')),
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  UNIQUE (rule, topic_key)
);

CREATE INDEX idx_insights_status ON insights(status, created_at);
CREATE INDEX idx_insights_type   ON insights(type);

CREATE TABLE capability_gaps (
  id          TEXT PRIMARY KEY,
  intent      TEXT NOT NULL,
  intent_key  TEXT NOT NULL UNIQUE,
  status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'proposed', 'closed')),
  occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences >= 1),
  trace_id    TEXT,
  first_seen  TEXT NOT NULL,
  last_seen   TEXT NOT NULL
);

CREATE INDEX idx_capability_gaps_status ON capability_gaps(status, last_seen);

CREATE TABLE capability_proposals (
  id            TEXT PRIMARY KEY,
  gap_id        TEXT NOT NULL REFERENCES capability_gaps(id) ON DELETE CASCADE,
  agent_id      TEXT NOT NULL,
  capability    TEXT NOT NULL,
  proposal_json TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'pending_approval' CHECK (status IN (
                  'pending_approval', 'sandbox_testing', 'pending_confirmation',
                  'confirmed', 'registered', 'sandbox_failed', 'rejected')),
  sandbox_json  TEXT,
  approved_by   TEXT,
  approved_at   TEXT,
  confirmed_by  TEXT,
  confirmed_at  TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);

CREATE INDEX idx_proposals_status ON capability_proposals(status, created_at);

CREATE TABLE insight_impacts (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  insight_id   TEXT NOT NULL REFERENCES insights(id) ON DELETE CASCADE,
  action       TEXT NOT NULL CHECK (action IN ('adopt', 'dismiss')),
  actor        TEXT NOT NULL,
  feedback     TEXT,
  shift_json   TEXT NOT NULL,
  created_at   TEXT NOT NULL
);

CREATE INDEX idx_insight_impacts_created ON insight_impacts(created_at);

CREATE TABLE capability_registry_p6 (
  agent_id         TEXT PRIMARY KEY,
  capability       TEXT NOT NULL UNIQUE,
  input_schema     TEXT NOT NULL,
  output_schema    TEXT NOT NULL,
  sla_json         TEXT NOT NULL,
  permissions_json TEXT NOT NULL,
  version          TEXT NOT NULL,
  state            TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active', 'disabled', 'pending')),
  proposal_id      TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL
);

INSERT INTO capability_registry_p6 (
  agent_id, capability, input_schema, output_schema, sla_json, permissions_json,
  version, state, proposal_id, created_at, updated_at)
SELECT agent_id, capability, input_schema, output_schema, sla_json, permissions_json,
       version, state, NULL, created_at, updated_at
FROM capability_registry;

DROP TABLE capability_registry;

ALTER TABLE capability_registry_p6 RENAME TO capability_registry;

CREATE INDEX idx_capability_state ON capability_registry(state);
CREATE INDEX idx_capability_proposal ON capability_registry(proposal_id);

CREATE TRIGGER trg_capability_insert_needs_confirmation
BEFORE INSERT ON capability_registry
WHEN NEW.proposal_id IS NOT NULL
 AND NEW.state <> 'pending'
 AND NOT EXISTS (
   SELECT 1 FROM capability_proposals p
   WHERE p.id = NEW.proposal_id AND p.status = 'confirmed'
 )
BEGIN
  SELECT RAISE(ABORT, 'proposal capability cannot be active before human confirmation'); END;

CREATE TRIGGER trg_capability_update_needs_confirmation
BEFORE UPDATE ON capability_registry
WHEN NEW.proposal_id IS NOT NULL
 AND NEW.state <> 'pending'
 AND NOT EXISTS (
   SELECT 1 FROM capability_proposals p
   WHERE p.id = NEW.proposal_id AND p.status = 'confirmed'
 )
BEGIN
  SELECT RAISE(ABORT, 'proposal capability cannot leave pending before human confirmation'); END;

PRAGMA user_version = 9;
