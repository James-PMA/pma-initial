DROP INDEX IF EXISTS idx_dispatch_reports_order;
DROP TABLE IF EXISTS dispatch_reports;
DROP INDEX IF EXISTS idx_dispatch_milestones_order;
DROP INDEX IF EXISTS idx_dispatch_milestones_due;
DROP TABLE IF EXISTS dispatch_milestones;
DROP INDEX IF EXISTS idx_dispatch_orders_assignee;
DROP INDEX IF EXISTS idx_dispatch_orders_status;
DROP TABLE IF EXISTS dispatch_orders;

PRAGMA user_version = 12;
