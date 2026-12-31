-- 001_init 回滚：与 up 逆序删干净。FTS5 虚表必须 DROP TABLE 而不能 DELETE。
DROP TABLE IF EXISTS eval_runs;
DROP TABLE IF EXISTS eval_cases;
DROP TABLE IF EXISTS cards_fts;
DROP TABLE IF EXISTS card_embeddings;
DROP TABLE IF EXISTS card_entities;
DROP TABLE IF EXISTS entities;
DROP TABLE IF EXISTS raw_segments;
DROP TABLE IF EXISTS cards;

PRAGMA user_version = 0;
