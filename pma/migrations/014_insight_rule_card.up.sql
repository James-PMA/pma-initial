-- 014 洞察转规则后留下去向（D-197 补记）
--
-- 为什么加列而不从审计推算：面板每次列洞察都要回答「这条转了没有、转到哪张卡」。
-- 审计表是只增历史（action=insight.to_rule），按 target 反查等于把日志当状态用 ——
-- 一条 json 明细里还要正则抠卡号，且历史清理（D-147 那类）一删就全错。
-- 状态归状态表：insights 一行一条洞察，去向就挂在它身上。
--
-- 只加一列、可空、无默认值：没转过就是 NULL，不需要回填旧值。
ALTER TABLE insights ADD COLUMN rule_card_id TEXT;

-- 与 001-013 同约定：升到 014。/health 的 db_user_version 读的就是它。
PRAGMA user_version = 14;
