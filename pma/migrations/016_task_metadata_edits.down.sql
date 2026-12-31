-- Never discard applied approval/evidence receipts during a schema rollback.
CREATE TEMP TABLE metadata_rollback_guard(n INTEGER CHECK(n=0));
INSERT INTO metadata_rollback_guard SELECT COUNT(*) FROM task_metadata_edits;
DROP TABLE task_metadata_edits;
DROP TABLE metadata_rollback_guard;
PRAGMA user_version = 15;
