-- Replaces lossy inline revision snippets as the source for content recovery.
CREATE TABLE IF NOT EXISTS memory_versions (
 id INTEGER PRIMARY KEY AUTOINCREMENT,
 card_id TEXT NOT NULL REFERENCES cards(id) ON DELETE CASCADE,
 saved_at TEXT NOT NULL, actor TEXT NOT NULL, reason TEXT NOT NULL,
 snapshot TEXT NOT NULL CHECK(json_valid(snapshot))
);
CREATE INDEX IF NOT EXISTS memory_versions_card ON memory_versions(card_id,id DESC);
PRAGMA user_version=18;
