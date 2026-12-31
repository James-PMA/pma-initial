-- 001_init: P1 记忆闭环所需表结构（cards / raw / entities / eval）
-- 无 edges（P1 范围外）。

CREATE TABLE IF NOT EXISTS cards (
  id             TEXT PRIMARY KEY,
  schema_version TEXT    NOT NULL,
  kind           TEXT    NOT NULL CHECK (kind IN ('event_index', 'event_detail')),
  parent_id      TEXT    REFERENCES cards(id) ON DELETE CASCADE,
  title          TEXT    NOT NULL,
  summary        TEXT    NOT NULL,
  detail         TEXT,
  event_type     TEXT    NOT NULL,
  state          TEXT    NOT NULL DEFAULT 'active',
  importance     REAL    NOT NULL DEFAULT 0.5 CHECK (importance BETWEEN 0 AND 1),
  confidence     REAL    NOT NULL DEFAULT 0.5 CHECK (confidence BETWEEN 0 AND 1),
  decay          REAL    NOT NULL DEFAULT 0.0 CHECK (decay BETWEEN 0 AND 1),
  event_time     TEXT    NOT NULL,
  place          TEXT,
  source         TEXT    NOT NULL DEFAULT 'api',
  raw_segment_id TEXT,
  content_hash   TEXT    NOT NULL UNIQUE,
  last_accessed  TEXT,
  access_count   INTEGER NOT NULL DEFAULT 0 CHECK (access_count >= 0),
  created_at     TEXT    NOT NULL,
  updated_at     TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_cards_kind       ON cards(kind);
CREATE INDEX IF NOT EXISTS idx_cards_event_time ON cards(event_time);
CREATE INDEX IF NOT EXISTS idx_cards_type_state ON cards(event_type, state);
CREATE INDEX IF NOT EXISTS idx_cards_parent     ON cards(parent_id);

CREATE TABLE IF NOT EXISTS raw_segments (
  id         TEXT PRIMARY KEY,
  card_id    TEXT    NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  text       TEXT    NOT NULL,
  char_count INTEGER NOT NULL,
  sha256     TEXT    NOT NULL,
  created_at TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_raw_card ON raw_segments(card_id);
CREATE INDEX IF NOT EXISTS idx_raw_sha  ON raw_segments(sha256);

-- 只做实体 upsert，不建实体间关系（P1 范围外：edges）
CREATE TABLE IF NOT EXISTS entities (
  id            TEXT PRIMARY KEY,
  name          TEXT    NOT NULL,
  norm_name     TEXT    NOT NULL UNIQUE,
  kind          TEXT    NOT NULL CHECK (kind IN ('person', 'place', 'org', 'topic', 'other')),
  mention_count INTEGER NOT NULL DEFAULT 1 CHECK (mention_count >= 0),
  first_seen    TEXT    NOT NULL,
  last_seen     TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS card_entities (
  card_id   TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
  entity_id TEXT NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  role      TEXT NOT NULL DEFAULT 'mention'
             CHECK (role IN ('mention', 'subject', 'place', 'topic')),
  PRIMARY KEY (card_id, entity_id, role)
);

CREATE INDEX IF NOT EXISTS idx_card_entities_entity ON card_entities(entity_id);

CREATE TABLE IF NOT EXISTS card_embeddings (
  card_id    TEXT PRIMARY KEY REFERENCES cards(id) ON DELETE CASCADE,
  model      TEXT    NOT NULL,
  dim        INTEGER NOT NULL,
  vector     BLOB    NOT NULL,
  created_at TEXT    NOT NULL
);

-- 中文没有空格，unicode61 会把整句当一个 token，故另存一列 CJK 字符 bigram
-- 予先切分后的文本参与 FTS；title/summary 原样入列服务拉丁文与英文查询。
CREATE VIRTUAL TABLE IF NOT EXISTS cards_fts USING fts5(
  card_id UNINDEXED,
  title,
  summary,
  bigram,
  tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TABLE IF NOT EXISTS eval_cases (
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

CREATE TABLE IF NOT EXISTS eval_runs (
  id           TEXT PRIMARY KEY,
  started_at   TEXT NOT NULL,
  finished_at  TEXT,
  config_json  TEXT NOT NULL,
  metrics_json TEXT,
  notes        TEXT
);

PRAGMA user_version = 1;
