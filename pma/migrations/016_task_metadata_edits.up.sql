CREATE TABLE task_metadata_edits (
 manifest_id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES tasks(id),
 manifest_json TEXT NOT NULL,
 before_json TEXT NOT NULL,
 after_json TEXT NOT NULL,
 approval_sha256 TEXT NOT NULL,
 approved_by TEXT NOT NULL,
 applied_at TEXT NOT NULL
);
PRAGMA user_version = 16;
