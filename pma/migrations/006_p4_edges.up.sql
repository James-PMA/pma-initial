-- 006_p4_edges: 记忆图的边表（SQLite 边表 + SQL，不引入图数据库）。
--
-- 节点 id 有两个命名空间，用前缀区分，不额外加 node_kind 列：
--   ec_/ed_/ro_/sk_/rt_/ri_/sf_  → cards.id
--   en_                          → entities.id
-- 为什么必须有实体节点：participated_by / occurred_at / located_in / purpose 的末端
-- 本来就是人、地点、组织、目的，它们从 P1 起就在 entities 表里，不是卡片。
-- 若给每个实体造一张「人名卡」，检索结果里会塞满人名与地名，记忆图和记忆本体混成一团，
-- 而且「同一人物出现在 3+ 条事件」这类结构信息会被稀释成一张张没有内容的卡。
--
-- sensitivity 没有 DEFAULT：写入时必须显式给值，值只能由代码按 max(两端节点) 算出来。
-- 「不给默认值」本身就是一条约束 —— 想凭默认值悄悄建成 api_ok 是写不进去的。

CREATE TABLE edges (
  id             TEXT PRIMARY KEY,
  from_id        TEXT NOT NULL,
  to_id          TEXT NOT NULL,
  type           TEXT NOT NULL CHECK (type IN (
                   'participated_by', 'occurred_at', 'located_in',
                   'belongs_to', 'purpose', 'similar', 'depends_on')),
  weight         REAL NOT NULL DEFAULT 1.0 CHECK (weight BETWEEN 0 AND 1),
  confidence     REAL NOT NULL DEFAULT 0.5 CHECK (confidence BETWEEN 0 AND 1),
  state          TEXT NOT NULL DEFAULT 'active'
                   CHECK (state IN ('active', 'cooling', 'grayed', 'archived')),
  sensitivity    TEXT NOT NULL CHECK (sensitivity IN ('local_only', 'api_ok')),
  source_card_id TEXT,
  created_at     TEXT NOT NULL,
  last_used      TEXT NOT NULL,
  CHECK (from_id != to_id),
  UNIQUE (from_id, to_id, type)
);

CREATE INDEX idx_edges_from        ON edges(from_id);
CREATE INDEX idx_edges_to          ON edges(to_id);
CREATE INDEX idx_edges_type_state  ON edges(type, state);
CREATE INDEX idx_edges_sensitivity ON edges(sensitivity);
CREATE INDEX idx_edges_source      ON edges(source_card_id);

PRAGMA user_version = 6;
