-- requires: foreign_keys=off
-- 012_edge_relations.down: 回到 7 种关系。
--
-- 降级是有损的：新口径独有的 11 种边在旧 CHECK 下写不进去，
-- 这里统一降级为 'similar'（弱关联）而不是 DELETE —— 关系还在，
-- 只是丢掉了「是哪一种关系」。删行会让「谁派的单」这种信息彻底消失，
-- 而降级至少还能被 related/similar 检索到。
--
-- 注意：这一句 UPDATE 必须在新表建好之后、搬数据之前执行；
-- 顺序颠倒会因旧表 CHECK 拒绝而整段回滚。

CREATE TABLE edges_old (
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

INSERT INTO edges_old (
  id, from_id, to_id, type, weight, confidence, state,
  sensitivity, source_card_id, created_at, last_used
)
SELECT
  id, from_id, to_id,
  CASE WHEN type IN ('participated_by', 'occurred_at', 'located_in',
                     'belongs_to', 'purpose', 'similar', 'depends_on')
       THEN type ELSE 'similar' END,
  weight, confidence, state,
  sensitivity, source_card_id, created_at, last_used
FROM edges;

DROP TABLE edges;

ALTER TABLE edges_old RENAME TO edges;

CREATE INDEX idx_edges_from        ON edges(from_id);
CREATE INDEX idx_edges_to          ON edges(to_id);
CREATE INDEX idx_edges_type_state  ON edges(type, state);
CREATE INDEX idx_edges_sensitivity ON edges(sensitivity);
CREATE INDEX idx_edges_source      ON edges(source_card_id);

PRAGMA user_version = 11;
