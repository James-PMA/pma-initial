-- 010_p7_error_cards: 错题本（模式 + 错题卡 + 复发记录）。
--
-- ## 为什么不是一张自由文本的「错误日志」
--
-- 错误日志的通病是「记了，但用不上」，原因有三个，每个都用一处结构去堵：
--
-- 1) 自由命名 → 每次起一个新标签，同类错永远只有一次，「这一类错犯了 5 次」查不出来。
--    对策：模式单独建表，错题卡外键指向它。模式集合是有限且要显式注册的。
-- 2) 只记不验 → 每条都写「下次注意」，没有任何一条能拦住下一次。
--    对策：status 是进程态（open / text_only / guarded / accepted），不是标签；
--    且声称 guarded 必须写清楚拦在哪（guard_ref），由 CHECK 强制。
-- 3) 复发看不见 → 同一个错犯了第二遍，记录里还是第一次那条，看不出这是复发。
--    对策：复发单独记事件表，父卡的 recurrence 由触发器维护。
--
-- ## 为什么 found_by 是列而不是备注
--
-- 「这些错是我自己发现的，还是用户/工具/对手方给我翻出来的」是判断自查有没有用的
-- 唯一证据。如果我 90% 的错是用户发现的，那么所有「我会注意」都是空话，要改的是
-- 自查机制而不是态度。这个比例必须能一条 SQL 查出来，写进备注就永远没人统计。
--
-- ## 为什么 guarded 必须有 guard_ref
--
-- 「已经加了规矩」和「已经被拦住」不是一回事。文字规矩只有被读到才生效，
-- 它属于 text_only，不属于 guarded。能算 guarded 的只有三种：机械校验（脚本、
-- CHECK、触发器）、对手方判据（有人可以拿它驳回我）、外部工具强制。
-- 所以这条 CHECK 是：
--
--   CHECK (status = 'open' OR guard_ref IS NOT NULL)
--
-- 想标 guarded 又指不出拦在哪，SQLite 直接拒绝。靠自觉的自我评估在这一层就断掉了。
--
-- ## 为什么复发计数交给触发器
--
-- 「记了复发但忘了改计数」本身就是这个本子要治的那类错（动作未生效）。
-- 如果把计数做成调用方的约定，第一万次复发就会悄悄漏掉。触发器让计数不可能不同步。
--
-- ## 为什么不并进 cards 表
--
-- 记忆池装的是「用户的世界」：项目、决定、人、数字。错题本装的是「我的行为」，
-- 是元层。混进同一个池会污染检索结果和早报（用户问「某项投资进展」时不该检索到
-- 我自己的蠢事），而 kind 的 CHECK 加值要重建整张表，代价大于收益。
-- 两者靠 topic 上的关联在洞察层汇合，不靠同表。
--
-- 注意：迁移脚本按行剥注释，触发器里不能出现行内注释；
-- `SELECT RAISE(...); END;` 必须与 END 同行。

CREATE TABLE error_patterns (
  key            TEXT PRIMARY KEY,
  label          TEXT NOT NULL,
  root_cause     TEXT NOT NULL,
  countermeasure TEXT NOT NULL,
  created_at     TEXT NOT NULL
);

CREATE TABLE error_cards (
  id               TEXT PRIMARY KEY,
  occurred_at      TEXT NOT NULL,
  scene            TEXT NOT NULL,
  claim            TEXT NOT NULL,
  truth            TEXT NOT NULL,
  evidence         TEXT NOT NULL,
  pattern_key      TEXT NOT NULL REFERENCES error_patterns(key),
  severity         TEXT NOT NULL CHECK (severity IN ('P0', 'P1', 'P2')),
  found_by         TEXT NOT NULL CHECK (found_by IN ('self', 'user', 'tool', 'agent')),
  status           TEXT NOT NULL DEFAULT 'open'
                     CHECK (status IN ('open', 'text_only', 'guarded', 'accepted')),
  guard_ref        TEXT,
  recurrence       INTEGER NOT NULL DEFAULT 0 CHECK (recurrence >= 0),
  last_recurred_at TEXT,
  created_at       TEXT NOT NULL,
  updated_at       TEXT NOT NULL,
  CHECK (status = 'open' OR guard_ref IS NOT NULL)
);

CREATE TABLE error_recurrences (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  error_id    TEXT NOT NULL REFERENCES error_cards(id) ON DELETE CASCADE,
  occurred_at TEXT NOT NULL,
  note        TEXT NOT NULL,
  created_at  TEXT NOT NULL
);

CREATE INDEX idx_error_cards_pattern ON error_cards(pattern_key, status);

CREATE INDEX idx_error_cards_status ON error_cards(status, occurred_at DESC);

CREATE INDEX idx_error_recurrences_card ON error_recurrences(error_id, occurred_at);

CREATE TRIGGER trg_error_recurrence_insert
AFTER INSERT ON error_recurrences
BEGIN
  UPDATE error_cards
     SET recurrence = recurrence + 1,
         last_recurred_at = NEW.occurred_at,
         updated_at = NEW.created_at
   WHERE id = NEW.error_id; END;

CREATE TRIGGER trg_error_recurrence_delete
AFTER DELETE ON error_recurrences
BEGIN
  UPDATE error_cards
     SET recurrence = (SELECT COUNT(*) FROM error_recurrences WHERE error_id = OLD.error_id),
         updated_at = datetime('now')
   WHERE id = OLD.error_id; END;

CREATE VIEW v_error_pattern_stats AS
SELECT p.key                                        AS pattern_key,
       p.label                                      AS label,
       COUNT(c.id)                                  AS cards,
       COALESCE(SUM(c.recurrence), 0)               AS recurrences,
       COUNT(c.id) + COALESCE(SUM(c.recurrence), 0) AS occurrences,
       SUM(CASE WHEN c.status IN ('open', 'text_only') THEN 1 ELSE 0 END) AS unguarded,
       MAX(c.occurred_at)                           AS last_at
  FROM error_patterns p
  LEFT JOIN error_cards c ON c.pattern_key = p.key
 GROUP BY p.key;

PRAGMA user_version = 10;
