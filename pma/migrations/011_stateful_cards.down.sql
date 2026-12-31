-- 011_stateful_cards 的回滚。
--
-- 回滚前先把 superseded 还原成 active：否则删掉 subject_key 之后，
-- 这些卡会以「一个已失效的状态」留在池子里 —— 既不在任何主体的当前链上，
-- 也没有指针说明它被谁取代，比回滚前更糟。
--
-- 顺序：先还原数据，再删索引，最后删列（SQLite 3.35+ 支持 DROP COLUMN）。

UPDATE cards SET state = 'active' WHERE state = 'superseded';

UPDATE cards SET superseded_by = NULL WHERE superseded_by IS NOT NULL;

DROP INDEX IF EXISTS idx_cards_subject;

ALTER TABLE cards DROP COLUMN superseded_at;

ALTER TABLE cards DROP COLUMN superseded_by;

ALTER TABLE cards DROP COLUMN subject_key;

PRAGMA user_version = 10;
