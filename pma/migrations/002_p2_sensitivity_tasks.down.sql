-- 002 down：回到 P1 结构，不留残列/残表。
-- 顺序：先删索引与子表（task_events 依赖 tasks），再逐列 DROP。
DROP INDEX IF EXISTS idx_task_events_task;
DROP INDEX IF EXISTS idx_tasks_sensitivity;
DROP INDEX IF EXISTS idx_tasks_card;
DROP INDEX IF EXISTS idx_tasks_status;
DROP TABLE IF EXISTS task_events;
DROP TABLE IF EXISTS tasks;

ALTER TABLE raw_segments DROP COLUMN sensitivity;
ALTER TABLE cards DROP COLUMN meta_json;
ALTER TABLE cards DROP COLUMN cloud_exposed_at;
ALTER TABLE cards DROP COLUMN sensitivity_reason;
ALTER TABLE cards DROP COLUMN sensitivity;

PRAGMA user_version = 1;
