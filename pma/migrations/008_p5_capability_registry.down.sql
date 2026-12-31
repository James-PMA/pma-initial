-- 008 down: 回到 user_version = 7（删掉能力注册表与代理链路）。
--
-- 有损且**不可重建**：trace 是运行期产生的记录，删表即丢失（不像 edges 能从卡片重建）。
-- 降级前若需要保留证据，先 `sqlite3 data/pma.db ".dump agent_traces"` 导出。
-- 注册表本身可以从代码里的 AUTHORS 重新 seed，故这部分可重建。

DROP INDEX IF EXISTS idx_agent_trace_steps_trace;
DROP TABLE IF EXISTS agent_trace_steps;

DROP INDEX IF EXISTS idx_agent_traces_status;
DROP INDEX IF EXISTS idx_agent_traces_created;
DROP TABLE IF EXISTS agent_traces;

DROP INDEX IF EXISTS idx_capability_state;
DROP TABLE IF EXISTS capability_registry;

PRAGMA user_version = 7;
