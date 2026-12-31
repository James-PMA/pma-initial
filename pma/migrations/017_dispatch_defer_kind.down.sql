-- 017 down：把 dispatch_reports.kind 退回不含 'defer' 的四类 + anomaly。
-- 先把 defer 行删掉再重建，否则搬数据时会被新表的 CHECK 拒掉（整个迁移回滚）。
--
-- requires: foreign_keys=off

DELETE FROM dispatch_reports WHERE kind = 'defer';

CREATE TABLE dispatch_reports_old (
  id          TEXT PRIMARY KEY,
  order_id    TEXT NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL
              CHECK (kind IN ('open', 'progress', 'milestone', 'anomaly', 'close')),
  body        TEXT NOT NULL,
  actor       TEXT NOT NULL DEFAULT 'agent',
  created_at  TEXT NOT NULL
);

INSERT INTO dispatch_reports_old (id, order_id, kind, body, actor, created_at)
  SELECT id, order_id, kind, body, actor, created_at FROM dispatch_reports;

DROP TABLE dispatch_reports;

ALTER TABLE dispatch_reports_old RENAME TO dispatch_reports;

CREATE INDEX IF NOT EXISTS idx_dispatch_reports_order
  ON dispatch_reports(order_id, created_at);

PRAGMA user_version = 16;
