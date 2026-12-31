-- 006_p4_edges.down: 降级即删边表（边是派生结构，可从卡片与实体重建）。
-- 有损但可重建：down 之后 edges 全部丢失，重跑 up 需要重新 build（scripts/build_edges.py）。

DROP INDEX IF EXISTS idx_edges_source;
DROP INDEX IF EXISTS idx_edges_sensitivity;
DROP INDEX IF EXISTS idx_edges_type_state;
DROP INDEX IF EXISTS idx_edges_to;
DROP INDEX IF EXISTS idx_edges_from;

DROP TABLE IF EXISTS edges;

PRAGMA user_version = 5;
