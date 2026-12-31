-- 017_dispatch_defer_kind: dispatch_reports.kind 增加 'defer'（D-248 延期）
--
-- 现场：`confirms` 的口径里写着「确认 / 终止 / 延期」三选一，但只有「问」没有「执行」。
-- 要延期只能手改 tasks.due_time，改完既不知道推了几次，也没留下理由。
-- 补脚本时撞上这张表的 CHECK：延期是派单上确实发生过、而且需要能被数到的事件
-- （第几次、推了几天），塞进 'progress' 会让「进展」这个词同时指两件事。
--
-- 为什么必须重建：`kind` 的 CHECK 无法 ALTER（SQLite 不支持改约束），
-- 只能按官方 12 步走「建新表 → 搬数据 → DROP → RENAME」。
-- dispatch_reports 没有被任何表引用，但 DROP 仍会触发隐式 DELETE，
-- 关外键是保险：这条链上将来若有人加了子表，不应因为一次改约束被静默清空。
--
-- requires: foreign_keys=off

CREATE TABLE dispatch_reports_new (
  id          TEXT PRIMARY KEY,
  order_id    TEXT NOT NULL REFERENCES dispatch_orders(id) ON DELETE CASCADE,
  kind        TEXT NOT NULL
              CHECK (kind IN ('open', 'progress', 'milestone', 'anomaly', 'defer', 'close')),
  body        TEXT NOT NULL,
  actor       TEXT NOT NULL DEFAULT 'agent',
  created_at  TEXT NOT NULL
);

INSERT INTO dispatch_reports_new (id, order_id, kind, body, actor, created_at)
  SELECT id, order_id, kind, body, actor, created_at FROM dispatch_reports;

DROP TABLE dispatch_reports;

ALTER TABLE dispatch_reports_new RENAME TO dispatch_reports;

CREATE INDEX IF NOT EXISTS idx_dispatch_reports_order
  ON dispatch_reports(order_id, created_at);

-- 与 001-016 同约定：升到 017。少这一行，PRAGMA user_version 会停在 16，
-- 而 /health 的 db_user_version 读的就是它 —— 版本号对不上，排查时第一步就被误导。
PRAGMA user_version = 17;
