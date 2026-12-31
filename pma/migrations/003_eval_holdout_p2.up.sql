-- 003: eval_cases.split 增加 'holdout_p2'
-- SQLite 不支持修改 CHECK 约束，只能重建表：建新表 → 搬数据 → 删旧表 → 改名。
-- 不加 holdout_p2 的替代方案是把 holdout 放到别的表，但任务卡明确要求
-- 「存 eval_cases 表 split=holdout_p2」，且保持一张用例表更便于统一跑评测。

CREATE TABLE eval_cases_new (
  id               TEXT PRIMARY KEY,
  case_key         TEXT    NOT NULL UNIQUE,
  split            TEXT    NOT NULL CHECK (split IN ('dev', 'holdout', 'holdout_p2')),
  query            TEXT    NOT NULL,
  filters_json     TEXT    NOT NULL DEFAULT '{}',
  expected_json    TEXT    NOT NULL DEFAULT '[]',
  expect_no_result INTEGER NOT NULL DEFAULT 0 CHECK (expect_no_result IN (0, 1)),
  notes            TEXT,
  created_at       TEXT    NOT NULL
);

INSERT INTO eval_cases_new(id, case_key, split, query, filters_json, expected_json,
                           expect_no_result, notes, created_at)
SELECT id, case_key, split, query, filters_json, expected_json,
       expect_no_result, notes, created_at
  FROM eval_cases;

DROP TABLE eval_cases;
ALTER TABLE eval_cases_new RENAME TO eval_cases;

PRAGMA user_version = 3;
