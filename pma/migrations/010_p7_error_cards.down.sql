-- 010_p7_error_cards 的回滚：先删视图与触发器，再删表。
-- 顺序不能反：视图引用 error_cards，触发器挂在表上，DROP TABLE 会连带删触发器，
-- 但显式删除更清楚，也让本脚本在只跑了一半的库上仍可重复执行。

DROP VIEW IF EXISTS v_error_pattern_stats;

DROP TRIGGER IF EXISTS trg_error_recurrence_insert;

DROP TRIGGER IF EXISTS trg_error_recurrence_delete;

DROP INDEX IF EXISTS idx_error_recurrences_card;

DROP INDEX IF EXISTS idx_error_cards_status;

DROP INDEX IF EXISTS idx_error_cards_pattern;

DROP TABLE IF EXISTS error_recurrences;

DROP TABLE IF EXISTS error_cards;

DROP TABLE IF EXISTS error_patterns;

PRAGMA user_version = 9;
