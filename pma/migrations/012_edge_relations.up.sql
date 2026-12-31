-- requires: foreign_keys=off
-- 012_edge_relations: 边的关系类型从 7 种扩到 18 种，对齐 card-taxonomy-v1。
--
-- ## 为什么必须重建表
--
-- edges.type 的取值写在 CHECK 里，SQLite 不能 ALTER CHECK —— 只能按官方 12 步
-- 建新表、搬数据、换名。`-- requires: foreign_keys=off` 是给 db._run_script 的标记：
-- 重建期间必须关外键，否则 DROP TABLE 会按 CASCADE 清子行，属于静默数据丢失。
--
-- ## 为什么旧 7 种一条不删
--
-- 存量的 54 条边（purpose 25 / belongs_to 17 / participated_by 12）是 P4 起积累的
-- 实体与卡片关系。新口径不是把它们改名，而是「卡片与卡片之间」终于有了专门的词。
-- 旧词继续合法：participated_by（谁参与）、occurred_at（在哪发生）、purpose（为了什么）
-- 指的是实体，不是卡；similar 与 related_to 并存，前者是历史弱关联，后者是新口径。
--
-- ## 新增的 11 种各自解决什么
--
-- dispatched_to  这单派给谁执行（任务 → 能力）
-- applies        这单用了哪张技能（任务 → 技能）
-- derived_from   由什么沉淀出来（技能 → 项目；自律卡 → 事件）
-- assigned_by    谁派的单（任务 → 角色）
-- evidenced_by   凭什么这么说（主卡 → 证据副卡）
-- scored_by      分数从哪来（状态 → 度量副卡）
-- answers        哪张卡销掉了这个缺口（缺口 → 事件）
-- blocks         前置没完成卡住谁（任务 → 任务）
-- refines        迭代前一张（方法 → 方法）
-- supersedes     取代（新状态 → 旧状态；新偏好 → 旧偏好）
-- related_to     弱关联，降权不进主排序
--
-- 没有这些词，关系只能塞进 purpose 与 similar 两个大筐：想查「这个方法卡是谁教出来的」
-- 和「这个任务用了哪张技能」会返回同一批边，等于没有关系类型。

CREATE TABLE edges_new (
  id             TEXT PRIMARY KEY,
  from_id        TEXT NOT NULL,
  to_id          TEXT NOT NULL,
  type           TEXT NOT NULL CHECK (type IN (
                   -- 存量四类 + 三种结构边（P4，指向实体）
                   'participated_by', 'occurred_at', 'located_in',
                   'belongs_to', 'purpose', 'similar', 'depends_on',
                   -- 新口径 11 种（card-taxonomy-v1）
                   'related_to', 'dispatched_to', 'applies', 'derived_from',
                   'assigned_by', 'evidenced_by', 'scored_by', 'answers',
                   'blocks', 'refines', 'supersedes')),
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

INSERT INTO edges_new (
  id, from_id, to_id, type, weight, confidence, state,
  sensitivity, source_card_id, created_at, last_used
)
SELECT
  id, from_id, to_id, type, weight, confidence, state,
  sensitivity, source_card_id, created_at, last_used
FROM edges;

DROP TABLE edges;

ALTER TABLE edges_new RENAME TO edges;

CREATE INDEX idx_edges_from        ON edges(from_id);
CREATE INDEX idx_edges_to          ON edges(to_id);
CREATE INDEX idx_edges_type_state  ON edges(type, state);
CREATE INDEX idx_edges_sensitivity ON edges(sensitivity);
CREATE INDEX idx_edges_source      ON edges(source_card_id);

PRAGMA user_version = 12;
