-- 003 down：回到只允许 dev/holdout 的 CHECK。
-- 必须先删掉 holdout_p2 行，否则搬数据时会撞新表的 CHECK。
DELETE FROM eval_cases WHERE split = 'holdout_p2';

CREATE TABLE eval_cases_old (
  id               TEXT PRIMARY KEY,
  case_key         TEXT    NOT NULL UNIQUE,
  split            TEXT    NOT NULL CHECK (split IN ('dev', 'holdout')),
  query            TEXT    NOT NULL,
  filters_json     TEXT    NOT NULL DEFAULT '{}',
  expected_json    TEXT    NOT NULL DEFAULT '[]',
  expect_no_result INTEGER NOT NULL DEFAULT 0 CHECK (expect_no_result IN (0, 1)),
  notes            TEXT,
  created_at       TEXT    NOT NULL
);

INSERT INTO eval_cases_old(id, case_key, split, query, filters_json, expected_json,
                           expect_no_result, notes, created_at)
SELECT id, case_key, split, query, filters_json, expected_json,
       expect_no_result, notes, created_at
  FROM eval_cases;

DROP TABLE eval_cases;
ALTER TABLE eval_cases_old RENAME TO eval_cases;

PRAGMA user_version = 2;
