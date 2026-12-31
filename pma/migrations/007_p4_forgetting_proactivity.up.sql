-- 007_p4_forgetting_proactivity: 软遗忘与主动性所需的列与表。
--
-- cards.pinned          钉住的卡永不灰化（人工声明「这条别动」）。
-- cards.state_changed_at 进入当前状态的时刻。第 18 条要求「cooling 超过 grayed_after_days
--                        才 grayed」，这个时长只能从「进入 cooling 的时刻」算；
--                        用 last_accessed 代替会把两个阈值耦合成一个（两者都以最后一次访问为起点），
--                        于是 cooling_after_days 一旦调大，grayed 也跟着推迟，两个旋钮变成摆设。
--
-- 依赖 down 的顺序：先删引用了新列的索引，再删列（SQLite 不允许删被索引引用的列）。

ALTER TABLE cards ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0 CHECK (pinned IN (0, 1));

ALTER TABLE cards ADD COLUMN state_changed_at TEXT;

UPDATE cards SET state_changed_at = COALESCE(last_accessed, created_at, updated_at);

CREATE INDEX idx_cards_state ON cards(state);

CREATE INDEX idx_cards_pinned ON cards(pinned);

-- 主动性建议队列（第 31 条）：超预算的建议存这里，用户主动问起时按优先级返回。
CREATE TABLE pending_proactive (
  id            TEXT PRIMARY KEY,
  created_at    TEXT NOT NULL,
  level         TEXT NOT NULL CHECK (level IN ('L0', 'L1', 'L2', 'L3')),
  trigger       TEXT NOT NULL,
  title         TEXT NOT NULL,
  body          TEXT NOT NULL DEFAULT '',
  evidence_json TEXT NOT NULL DEFAULT '[]',
  status        TEXT NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'delivered', 'dismissed')),
  delivered_at  TEXT
);

CREATE INDEX idx_pending_proactive_status ON pending_proactive(status, level, created_at);

-- 运行期设置：主动性级别（用户可调，第 28 条）。放表里而不是再开一个配置文件 ——
-- 级别是「这台机器当前的行为」，要和库一起备份、一起回滚。
CREATE TABLE runtime_settings (
  key        TEXT PRIMARY KEY,
  value      TEXT NOT NULL,
  updated_at TEXT NOT NULL
);

INSERT INTO runtime_settings(key, value, updated_at)
VALUES ('proactivity_level', 'L1', strftime('%Y-%m-%dT%H:%M:%S+00:00', 'now'));

PRAGMA user_version = 7;
