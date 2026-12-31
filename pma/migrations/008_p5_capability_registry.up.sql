-- 008_p5_capability_registry: 能力注册表 + 代理调用链路（trace）。
--
-- 为什么能力要进库而不是写在代码里：
--   主 Agent 的路由必须是「查表决定交给谁」，否则「注册表」只是一份注释。
--   写进表之后，新增一个专业 Agent = 插一行，主 Agent 代码一个字不用改。
--
-- permissions_json 是本卡最关键的列：它是**最小授权的唯一来源**。
--   主 Agent 只按这一列决定「能给这个 Agent 看什么」，不按 Agent 自己声明，
--   也不按调用方要求。DrivingAgent 的 permissions 里 deny_content=true，
--   主 Agent 因此在分发前就砍掉正文，只给坐标 —— 而不是「先给正文、指望它别读」。
--
-- 为什么还要 agent_traces / agent_trace_steps：
--   D7 要求「通过 trace_id 查到完整链路」。审计（audit/*.jsonl）能查到「发生过什么」，
--   但它是一行一条的流水，既不保证同一次调用的行连续，也不携带结构化 payload；
--   要还原「路由命中了谁 → 给了谁哪几张卡 → 谁超时 → 谁和谁冲突」，
--   只能在业务侧存一份链路。审计与 trace 各司其职：前者回答「谁在什么时候动了什么」，
--   后者回答「这一次是怎么得出结论的」。
--
-- sensitivity 列不是可选项：trace 里存了传给 Agent 的卡片片段，
--   等于把卡片内容复制到另一张表。没有这一列，agent_traces 就成了绕过卡片层
--   敏感级的旁路 —— 查 trace 即可读到 local_only 卡的标题与摘要。
--   写入时按「本次投喂的卡片取 max」显式算出，不给默认值。

CREATE TABLE capability_registry (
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

CREATE INDEX idx_capability_state ON capability_registry(state);

CREATE TABLE agent_traces (
  id          TEXT PRIMARY KEY,
  intent      TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN (
                'ok', 'conflict', 'partial', 'denied',
                'no_capability_match', 'failed')),
  matched     INTEGER NOT NULL DEFAULT 0,
  sensitivity TEXT NOT NULL CHECK (sensitivity IN ('local_only', 'api_ok')),
  summary     TEXT NOT NULL,
  trace_json  TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE INDEX idx_agent_traces_created ON agent_traces(created_at);
CREATE INDEX idx_agent_traces_status  ON agent_traces(status);

CREATE TABLE agent_trace_steps (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id    TEXT NOT NULL REFERENCES agent_traces(id) ON DELETE CASCADE,
  seq         INTEGER NOT NULL,
  agent_id    TEXT NOT NULL,
  capability  TEXT NOT NULL,
  status      TEXT NOT NULL CHECK (status IN (
                'ok', 'denied', 'timeout', 'error', 'skipped')),
  confidence  REAL,
  latency_ms  INTEGER NOT NULL DEFAULT 0,
  detail_json TEXT NOT NULL,
  created_at  TEXT NOT NULL,
  UNIQUE (trace_id, seq)
);

CREATE INDEX idx_agent_trace_steps_trace ON agent_trace_steps(trace_id, seq);

PRAGMA user_version = 8;
