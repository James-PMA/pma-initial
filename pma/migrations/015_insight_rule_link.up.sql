-- 015 区分「自己转的」与「同规则旧快照」（D-197 补记三）
--
-- 现场：三条 `error_pattern_repeat` 快照共用一张规则卡，两条旧快照也被写上了
-- rule_card_id。只用一列的话，面板只能把这三种情况说成同一句话「已转规则」——
-- 用户当场追问「那是真的转了规则吗，按下按钮后」：他没按过那两条，界面却说转了。
-- 标签说错比不显示更糟，所以把来源单独记一列：
--   converted = 这条自己转过（有审计 insight.to_rule，卡是它建/改的）
--   snapshot  = 同一条规则的旧快照，只是指向那张卡
ALTER TABLE insights ADD COLUMN rule_link TEXT;

PRAGMA user_version = 15;
